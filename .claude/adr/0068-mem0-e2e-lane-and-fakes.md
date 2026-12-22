# ADR-0068: Mem0 E2E スイートの決定的 lane と fake の設計

## Status: accepted

## Context:
Mem0 の不具合は、これまで sandbox の手動 E2E（#135 のコメント 2 件）と本番ログで見つけてきた。#102（allow-list）、#103（grounding）、#136（100 件で切れる）がその例。どれも単体テストでは見えず、「実際の呼び出し元 → 実際の store」の経路を通して初めて表に出た。

手動 E2E には問題が 3 つあった。
- 本番データのコピー、実 OAuth、実 embedding が要るので、CI に載せられない。
- 結果が毎回変わる。
- 経路が多い。stdio / HTTP の MCP、hook daemon、`/ready`、slash command、Discord の `on_message`（recall と batch ingest）があり、それぞれ legacy / alpha の 2 通りがある。

テストのたびに本番（:8013、:8765、`/tmp/mem0_hook.sock`、`~/.mem0`）に触れる危険も大きい。デフォルト設定が本番の chroma と collection を向いているため。

## Decision:
**lane を 2 本に分ける**
- `mem0-e2e`（決定的、CI）: `tests/integration/mem0_e2e/` に置き、marker は `integration` と `mem0_e2e`。`scripts/run_test_lane.py mem0-e2e` で実行する。`vendor/mem0-alpha` を `PYTHONPATH` の先頭に置き、import した `llm_mem0` が vendor と同じ中身かを検査する。`test.yml` と `release.yml` に専用の job を置き、`check_release_gate.REQUIRED_JOBS` に加える。`integration` lane からは除外して、二重に実行しない。
- `mem0-e2e-live`（任意）: `MEM0_E2E_LIVE=1` のときだけ動く。実 LLM と実 embedding を使い、データはコピーだけ。品質は JSON で報告し、assert するのは安全性の不変条件だけにする。CI では実行しない。

**store は本物、LLM と embedding は fake**
- chroma: session ごとに（xdist なら worker ごとに）`chroma run` を ephemeral port と tmp dir で起動する。分離は collection 単位（world ごと）と snowflake 単位（テストごと）で取る。embedded モードも小さな module で確認する。`EphemeralClient` は bot が実際に取りうる構成ではないので使わない。
- embedder: `mem0.embeddings.openai.OpenAIEmbedding` を `FakeEmbedding` に差し替える。ASCII の語と CJK の 1-gram / 2-gram を blake2b で 256 次元に落として正規化する。語が重なるほど近くなるので、本番の閾値（dedup 0.15 / 0.35、関連度 1.2）がテストでも意味を持つ。
- LLM: 差し込み点は `services.mem0.client.get_anthropic_client` の 1 か所だけにする。legacy の helper も alpha の `BotOAuthBackend.complete` も、本物の `cli_messages_create` → `client.messages.create` を通る。そのため prompt の組み立て、応答の parse、fail-open の扱いはすべて本番のコードで動く。429 は本物の `anthropic.RateLimitError` で投げる（#115 の挙動をそのまま観察できる）。応答は `Script` で入力ごとに決まる。既定の抽出器は、`<user_text>` の平叙文をそのまま grounded fact にする。攻撃文も原文のまま保存されるので、防御は format / recall の時点で成立していなければならない（最悪ケースの抽出器）。
- サブプロセス: `tests/integration/mem0_e2e/_boot/sitecustomize.py` を `PYTHONPATH` の先頭に置き、`MEM0_E2E_FAKES=1` のときだけ同じ fake を post-import hook で入れる。MCP サーバーのコマンドラインは bot / systemd と同じまま。stdio は bot の `config.MCP_SERVERS_MEMORY` と `mcp_client._spawn_one` を使う。HTTP は手書きの JSON-RPC / SSE で叩く（壊れたフレームを送るため）。
- ネットワーク: test プロセスでもサブプロセスでも、loopback と unix socket 以外への `connect` と DNS 解決を例外にする。「ネットワークを使わない」を仮定ではなく強制にする。
- 決定性: sleep は使わず、deadline 付きの polling（bot の `_background_tasks` が全部終わるまで等）にする。マーカーは nodeid から作るので、実行ごとに同じ値になる。2 回連続で pass し、`-n 4` でも pass することを確認した。

**world は module スコープで経路ごとに作る**
- `services.mem0` は import 時に legacy / alpha を決める。そのため world（module fixture、`params=["legacy","alpha"]`）が env を設定し、`mem0` / `llm_mem0` / `services` / `bot` などを import し直し、teardown で元のモジュールに戻す。
- 共通の root conftest は、テストごとにプロセスの状態を snapshot する。module fixture はそれより先に動くので、bot の import（約 4 秒）は module ごとに 1 回で済む。

**不具合の扱い**
小さくて範囲内のものは直した（`/ready` の embedded モードで `str / "mem0_db"` が TypeError になる件）。それ以外は issue を立てて `xfail(strict=True, reason="#N")` にした（#140〜#143、既存の #115）。#136 は修正ブランチを merge 済みなので回帰テストにした。strict なので、直ると XPASS になって失敗し、xfail を外し忘れることがない。

## Consequences:
- 実際の呼び出し元から store までを、ネットワークなしで約 2 分（`-n 4`）で通せるようになった。CI の `mem0-e2e` job が release gate の必須条件になる。
- `test.yml` は今も kanae-prod 向けの PR では起動しない（branch filter が master / main / dev）。kanae-prod の PR では手元で lane を回した結果を貼る運用になる。filter の変更は別に判断する。
- fake の抽出器は文単位の「完全な」抽出器なので、本物のモデルが言い換えや取りこぼしをしたときの品質は測れない。品質は live lane で JSON として報告する。逆に言えば、決定的 lane が見ているのは「呼び出し元 → store → prompt」の配管と境界の正しさだけ。
- 関連度は hash embedding に依存する。ほぼ同じ文が多数並ぶような順位の比較は不安定なので、そういうテストは書かない（話題が異なる文で組む）。
- vendor（`llm_mem0`）、`mcp_mem0_server.py`、`services/mem0/*` の挙動を変える PR（#132 / #134 / #135、#136 の修正など）は、この lane の xfail の状態（XPASS で落ちる）で影響が分かる。
