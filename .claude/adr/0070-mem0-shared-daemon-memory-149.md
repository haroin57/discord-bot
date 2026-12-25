# ADR-0070: 共有 Mem0 デーモンのメモリ増加（#149）を、malloc の設定とプロセスの統合で止める

## Status: accepted

## Context:
`mcp-mem0-shared` と `mem0-hook-daemon` は、再起動してもすぐ数百 MB に戻り、その後も少しずつ増えていた。#149 で本番の smaps と、同じ条件の別プロセスでの再現実験を使って調べた。

**Python のオブジェクトは増えていなかった。** `sys.getallocatedblocks()` と `gc.get_objects()` は、検索を100回しても横ばいだった。増えていたのは次の3つ。

1. **初回リクエストでの遅延初期化（1回だけ）**: 起動直後の約 58MB が、最初の検索で約 300MB になる。中身はほとんどライブラリ（import のコード、Janome の辞書、pydantic など）。hook daemon と MCP サーバーは、これを**別々に二重に**持っていた。
2. **glibc malloc のスレッド別アリーナの断片化**: `asyncio.to_thread` の既定のプール（CPU 4 なら 8 本）と、assoc 索引を作り直すたびに新しく立てていたスレッドが、それぞれ別のアリーナに確保する。解放されたメモリは OS に返らず、触られないまま swap に押し出される。既定の設定では、検索100回で malloc の保持量が +48MB 増えた。
3. **放置された MCP セッション**: Claude Code は DELETE を送らずに終了する。そのセッションは `StreamableHTTPSessionManager._server_instances` に1件約 50KB ずつ残り続ける。mcp 1.26 には、セッションのタイムアウトが無い。

## Decision:
**1. 索引の作り直しを、1本の常駐スレッドで行う**（`services/mem0/assoc.py`）
- `IndexCache.get_or_refresh` は、作り直しのたびに `threading.Thread` を立てていた。これを `_RefreshWorker` に変える。モジュールで1つだけ持つ daemon スレッドとキューで動く。
- `ThreadPoolExecutor` は使わない。終了時にワーカーの終了を待つので、daemon スレッドだった頃と終了の挙動が変わってしまうため。
- stale を返す・失敗を記録する・重複を防ぐ、という今の動きは変えない。

**2. MCP サーバーの HTTP モードに、env で入れる機能を4つ足す**（`mcp_mem0_server.py`）
- `MCP_STATELESS_HTTP=1`: FastMCP の `stateless_http` を使う。ツールはセッションの状態を使っていない（`Context` で読むのは request のヘッダーだけ）。
- `MEM0_DEFAULT_EXECUTOR_WORKERS=N`: `to_thread` のプールの上限を決める。スレッドが減れば、アリーナも減る。
- `MEM0_MALLOC_TRIM_INTERVAL_S=S`: S 秒ごとに `malloc_trim(0)` を呼ぶ。glibc のときだけ動く。
- `MEM0_HOOK_SOCKET=/path`: `mem0_hook_daemon.py` と同じプロトコル（1行のクエリを受けて、整形した記憶のブロックを返す。0600）を、このプロセスの中で待ち受ける。Mem0 の一式を読み込むのが1回で済む。
- 起動は `mcp.run(transport="streamable-http")` をやめる。`FastMCP.run_streamable_http_async` と同じ uvicorn の設定で、`streamable_http_app()` の lifespan を包んで起動する。
- **env が未設定なら、今までと同じ動きになる。** stdio の起動経路も変えない。`mem0_hook_daemon.py` は残す（ロールバック用）。

**3. malloc のアリーナ数を `MALLOC_ARENA_MAX=2` にする**（systemd の env）
- 再現実験では、検索100回での増加が +48MB から +4MB になった。`malloc_trim` は、これと組み合わせたときだけ効いた（既定では -5MB、`MALLOC_ARENA_MAX=2` では -36MB）。

**4. 配備は2系統で行う**
- 正本は kanae-prod への PR。`infra/systemd/mcp-mem0-shared.service` の雛形にも、1〜3 の env と新しいメモリの上限を入れる。
  - ただし `MEM0_HOOK_SOCKET` は雛形に入れない。雛形は `PrivateTmp=yes` で `User=kanae-mem0` なので、Mac の hook（ssh で ubuntu として `/tmp/mem0_hook.sock` を呼ぶ）からは届かない。ソケットの置き場所は #135 の移行で決める。
- 今動いている共有サービスは、古い作業ツリーと overlay v2（`2ffb7ac`）で動いている（#117 / #130 / #135 は未完了）。kanae-prod のファイルをそのまま差し込むと、周りのモジュールと合わない。
  - そこで overlay の元のリポジトリで、`2ffb7ac` から同じ変更を移植したブランチを作る。
  - それを overlay v3 として `ctx-deploy-mem0shared-v3` で配備する。中身は次のとおり。
    - `mcp-mem0-shared` に env を入れる（`MEM0_HOOK_SOCKET=/tmp/mem0_hook.sock` を含む）。
    - `mem0-hook-daemon` は停止して disable する。
  - 失敗したら v2 と hook daemon に戻す。

## Consequences:
- 共有サービスのメモリが、hook daemon の分（約 300〜400MB）だけ減る。残る MCP サーバーも、初期化後はほぼ横ばいになる見込み（staging と本番の計測は #149 に記録する）。
- hook と MCP が同じプロセスになるので、MCP サーバーが落ちると hook も空を返す。ただし hook は今までも、失敗したら何も注入しない作りなので、プロンプトは止まらない。
- `mem0-hook-daemon` の unit とファイルは残る。#135 の移行で、雛形側に hook のソケットを足すときに削除を判断する。
- 2系統のコードは、#135 で共有サービスが release に移るまで手で揃える必要がある。overlay 側の変更は、この ADR の 1〜3 だけに限る。

## 検証（2026-12-22）:
**staging**: 本番の2つの unit を `/run/systemd/system` に複製した（`mem0s149-{mcp,hook}`、ポート 18013、別のソケット）。v2 の状態から始めて、`ctx-deploy-mem0shared-v3` の本物の `deploy.sh` / `rollback.sh` を流した。
- deploy → verify → rollback → deploy がすべて OK だった。bind の照合、env、ソケットの持ち主（MCP の PID、0600）、実行時のログ行、hook と MCP の煙テストを確かめた。
- その途中で不具合を1つ見つけた。`pipefail` の下で `journalctl | grep -q` を使うと、grep が先に終わって journalctl が SIGPIPE を受け、失敗と判定される。`grep -c` に直した。
- 負荷: hook のクエリ 200回、MCP の検索 30回（smart=False）、放置する HTTP initialize 200回。
  - プロセスの `RssAnon+VmSwap` の増加は、1回目が +7.4MB、2回目が +14.4MB。
  - スレッドは 10→10/11、fd は横ばい。
  - session id の発行は 0。
  - エラーは、1回目の計測区間が 0。2回目は 1 で、原因は実行中に本番の chroma が自分の上限（900M+256M）で OOM kill されたこと。
  - 比較として、#149 の再現実験（既定の設定）では検索100回で +48MB だった。
- cgroup の `memory.current + memory.swap.current` は、swap から戻ったあと swap cache に残るページを二重に数える。swap の圧力が高いときは増加の指標にならない（2回目は +111MB に見えた）。増加はプロセスの `RssAnon+VmSwap` で判断する。
- 上限は初期案の `MemoryHigh=450M` / `MemoryMax=600M` のままにする（観測したピークは 289MiB）。
- 別の発見: 長く使われていないあと、最初のクエリが 33〜42 秒かかった（swap からの読み戻し）。Mac の hook は 5 秒で諦めるので、間が空いた後の最初のプロンプトには記憶が入らない。これは今回の変更前（v2 と hook daemon、どちらもほぼ全部 swap に出ている）も同じ。

**本番**（2026-12-22 11:31、overlay v3、impl `5d46051`）:
- `deploy.sh` は DEPLOY OK、`--verify` は VERIFY OK。
- Mac の本物の hook と、Claude Code からの MCP `search`（通常と smart）が、どちらも記憶を返した。
- デプロイ後の1時間:
  - Traceback / ERROR / WARNING は 0。
  - session の作成ログは 0。
  - NRestarts は 0。
- 1分ごとに61回測った値（anon+swap）は、265 → 272MB だった（途中のピークは 302MB で、そこから戻っている）。スレッドは 10→11、fd は 73〜78。
  - 計測した時間帯の検索は 14回と少ない。実際のトラフィックでの長期の傾向は、引き続き見る。
- 2プロセス合計の anon+swap は、約 782MB から1プロセス約 270MB になった。
- 再起動の直後に、すでにつながっていたクライアントの再接続で `POST /mcp` 400 が 10件出た。どれも再 initialize して 200 に戻っている。400 は v2 のときから 1時間に 1件ほど出ている。
