# ADR-0065: 例外ログに中身を残し、vendored llm_mem0 のズレを起動時に検出する

## Status: accepted

## Context:
issue #121。2026-12-01 14:38 から 12-02 05:21 まで、`Mem0 retry persistence failed: TypeError` が 821 回出ていた。#104 のコードは deploy されたが、vendored の `llm_mem0`（`vendor/mem0-alpha`）は site-packages に再インストールされていなかった。そのため `bot_record` が新しいキーワード引数で古い `retry_batch` を呼んでいた。原因が 15 時間分からなかった理由は 2 つある。

1. ログが型名だけだった（`type(exc).__name__`）。`unexpected keyword argument 'deterministic'` が出ていればすぐ分かった。ほかにも `except Exception: pass` で何も残らない箇所があった（`bot_pipeline/prompt.py` の履歴注入、legacy の Mem0 context、lease の renew）。
2. インストール済みのパッケージが repo の vendor と一致しているかを確かめる仕組みが無かった。dist-info のバージョン（`0.3.2+botquality.4`）は同じままなので、バージョンを比べても分からない。

型名だけにしていたのは、ログ量と秘密の混入を気にしたためと考えられる。

## Decision:
**例外ログ**
- `services/failure_log.describe_exc(exc)`: `型名: メッセージ` を 1 行にして、`structured_log._redact_text` を通し、300 文字で切る。ログの引数にも、永続化する文字列（batch の `last_error`、dead-letter の記録）にも使う。JSON formatter は msg と traceback を redact するが、永続化する文字列は redact しないため。
- `RepeatedFailureLog`: 同じ種類（`describe_exc` が同じ）の失敗は、初回だけ traceback（exc_info）付きで出す。2 回目以降は件数を数え、最大 5 分に 1 回まとめて出す。種類が変わったら新しい traceback を出し、前の種類の未報告件数も添える。成功したら `recovered after N failure(s)` を INFO で出す。
- 適用した箇所: `bot_record` の retry 永続化・dead-letter 永続化・ingest の例外（`error` もメッセージ付きにする）・lease の renew（lease を失った理由も出す）・recovery tick・lineage recovery・legacy context、`_batch_io` のキャンセル時、`bot_pipeline/prompt.py` の履歴注入（fail-open は維持）。`services/free_code_bridge.py:144` は #124 の PR が同じ行を変えるので、ここでは触らない。

**vendor drift の検出**
- issue 案の `git rev-parse HEAD:vendor/mem0-alpha` は使わない。release は `git archive` を展開した `.git` の無いディレクトリから `pip install --no-deps ./vendor/mem0-alpha` するので、build 時にも実行時にも git が無いことがある。代わりに内容の digest を使う。
- `llm_mem0/_tree_digest.py`（stdlib のみ）が digest を定義する。対象は `pyproject.toml`・`setup.py`・`llm_mem0` 以下の `.py` と `py.typed` で、cache と生成ファイルは除く。
- `vendor/mem0-alpha/setup.py` は `build_py` を拡張するだけで、build ディレクトリに `llm_mem0/_build_info.py`（`VERSION` / `SOURCE_DIGEST` / `DIGEST_ALGORITHM`）を書く。source tree には書かない。メタデータは今までどおり `pyproject.toml` にある。
- 起動時（Mem0α の bootstrap）に `services/mem0/vendor_drift.check_at_startup()` を呼ぶ。checkout 側の `_tree_digest.py` をファイルパスから読み込み、checkout 側の vendor の digest を計算して、インストール済みの `_build_info.SOURCE_DIGEST` と比べる。一致しないとき、または `_build_info` が無いときは ERROR を出す（両方のバージョンと digest、再インストールのコマンドを含める）。結果は `/ready` の `subsystems.mem0.vendor` に出し、`mem0.ok=False`・`reason=vendor_drift` にする。`llm_mem0` が vendor の source から直接 import されている場合（テストの PYTHONPATH など）は `source`、vendor が無い場合は `unknown` として ok にする。
- CI（lint.yml の `vendor-version` job）: PR の base と HEAD で digest が違うのに、バージョン（public 部分と `+botquality.N`）が上がっていなければ失敗させる。

## Consequences:
- 同じ失敗が続いても、ログは初回の traceback と 5 分ごとの件数だけになる。今回のような 821 行が、原因の分かる数行になる。例外メッセージは redact 済みで 300 文字までなので、秘密やログ量の心配は formatter の redaction と上限で抑えられる。
- vendor を変えたのに再インストールしていない状態は、起動直後の ERROR と `/ready` の degraded で分かる。`/ready` を見ている release gate や外部の probe もこれを拾う。ただし degraded にするのは Mem0α の bootstrap が動いたとき（`MEM0_ALPHA_ENABLED=1`）だけ。
- **このパッケージ（`0.3.2+botquality.6`）より前にビルドされたものには `_build_info` が無い。** そのため、この PR を deploy したあと vendor を再インストールするまでは、正しく `vendor_drift`（`build_info_missing`）になる。release の流れでは毎回 venv を作り直すので問題にならない。mutable な venv では再インストールが必要。
- digest の対象を変えたら（`ALGORITHM` を上げる）、それ以前に作った wheel とは必ず不一致になる。これは再インストールを促すための仕様。
- `vendor/mem0-alpha` の packaged source を変える PR は、必ずバージョンを上げる必要がある。PROVENANCE.md や README.md だけの変更は対象外。
