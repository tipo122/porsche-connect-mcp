# porsche-connect-mcp

Porsche Connect（新 API `api.ppa.porsche.com/app`）の **MCP サーバ**（作者専用ツール）。
Claude などの MCP クライアントから、Taycan 相手に

- 車両の状態確認（バッテリー・位置・レンジ）
- EV 充電プラン込みのルート計算（`ROUTE_CALCULATE`）
- 充電スポット検索
- 目的地の住所解決（外部ジオコーダ）
- **ルート＋充電プランを実車のナビへ送信（`GUIDANCE_START`、既定 dry-run）**

を呼べる。プロトコルは隣の解析レポ
[`../porsche-connect-api-probe/docs/FINDINGS.md`](../porsche-connect-api-probe/docs/FINDINGS.md)
で実車相手に解明・検証済み（ROUTE_CALCULATE / GUIDANCE_START / POI 検索 / 住所解決要件 §13.6）。

> ⚠️ 非公式。Porsche の API をリバースエンジニアリングした解析に基づく個人利用ツール。
> 実車のナビに書き込む操作を含むので、送信系は既定 dry-run・明示確認必須にしてある。

## セットアップ（Docker）

このプロジェクトは Docker で動かす（ローカルに venv は作らない）。隣の
`porsche-connect-api-probe` と同じ流儀で、`make` が通常 PC / Anthropic クラウド
サンドボックスを自動判別する。

### 1. イメージのビルド

```bash
make build
```

開発コンテナに入って中で作業・テストしたいとき:

```bash
make up       # 開発コンテナを起動（ソースを /app にマウント）
make test     # import + stdio ハンドシェイク + ペイロード組立を検証
make shell    # コンテナ内シェル
```

### 2. ログイン（トークンの用意）

このサーバは **パスワード・S-PIN・CAPTCHA を一切扱わない**。ログインは
`pyporscheconnectapi` 付属の `porschecli` で一度だけ行い、生成される
セッションファイル（OAuth トークン）を読むだけ。

```bash
porschecli            # email + password（必要なら CAPTCHA）でログイン
```

`porschecli` が書き出したトークンファイルを、このリポジトリ直下に
`porsche.session` として置く（`.gitignore` 済み）。コンテナには `/app/porsche.session`
としてマウントされる。別の場所に置くときは `PORSCHE_SESSION` でフルパス指定。
探索順:

1. `PORSCHE_SESSION`（環境変数でフルパス指定。Docker 既定は `/app/porsche.session`）
2. `./porsche.session`
3. `~/.config/porsche-connect-mcp/porsche.session`
4. `~/.porsche.session`

> `porsche.session` にはアクセストークンが入る。`.gitignore` 済みで、**絶対にコミットしない**。
> アクセストークンは期限切れ時にライブラリが自動リフレッシュし、**更新されたトークンは
> サーバが同じファイルに書き戻す**（`porschecli` と同じ挙動。リフレッシュトークンが
> ローテーションされても次回起動時に最新を使える）。そのためファイルは**書き込み可能**で
> マウントすること。同じファイルを `porschecli` と共有してよいが、同時には使わない。

### 3. MCP クライアントに登録

MCP サーバは **stdio** で通信するので、クライアントが `docker run -i` でコンテナを
起動し、stdin/stdout 越しに JSON-RPC をやり取りする。Claude Desktop などの MCP 設定（例）:

```json
{
  "mcpServers": {
    "porsche-connect": {
      "command": "docker",
      "args": [
        "run", "-i", "--rm",
        "-v", "/Users/you/.config/porsche-connect-mcp:/data",
        "-e", "PORSCHE_SESSION=/data/porsche.session",
        "porsche-connect-mcp"
      ]
    }
  }
}
```

- イメージ名 `porsche-connect-mcp` は `make build`（= `docker compose build`）で作られる。
- トークンファイルを置いた**ディレクトリ**を絶対パスで、**読み書き可能**でマウントする
  （`:ro` にしない）。ディレクトリごとマウントすると書き戻しが原子的（一時ファイル→置換）に
  なる。ファイル単体のマウントでも動くが、その場合は上書き保存になる。
- デバッグで手動起動するだけなら `make run`（開発コンテナ内で stdio 起動）でもよい。

### 4. Cloud Run で動かす（任意）

HTTP モード（`MCP_TRANSPORT=streamable-http`）で Cloud Run に載せる雛形を
[`deploy/`](deploy/README.md) に用意している。トークンは Secret Manager 経由、
既定は **IAM 非公開**。`MODE=connector` で **OAuth 2.1（所有者パスフレーズ）付き**で公開し、
claude.ai のカスタムコネクタ（Web / iPhone / CarPlay の音声モード）から使える。
各ツールの結果には読み上げ用の短い `speech` が付き、実車への送信は dry-run →
口頭の了承 → `confirm=true`＋`plan_token` の順でしか行えない。

## ツール一覧

| ツール | 種別 | 説明 |
|---|---|---|
| `list_vehicles` | 読取 | アカウントの車両一覧（VIN はマスク表示） |
| `vehicle_status` | 読取 | バッテリー残量・位置・レンジ・capability |
| `calculate_route` | 読取 | `ROUTE_CALCULATE`。ルート＋充電ストップを計算（車には送らない） |
| `search_charging` | 読取 | 充電 POI 検索（`perimeter`＝地点周辺 / `path`＝ルート沿い） |
| `resolve_destination` | 読取 | 地名/住所↔座標を外部ジオコーダで解決し GUIDANCE 用トークンを生成 |
| `send_route_to_car` | **書込** | `ROUTE_CALCULATE`→`GUIDANCE_START`。**既定 dry-run**、`confirm=true` で実送信 |

### 使い方の例（Claude への指示イメージ）

- 「今の充電残量とどこにいるか教えて」→ `vehicle_status`
- 「自宅からミュンヘン中心部までのルートと充電計画を出して」→ `calculate_route`
- 「そのルートを車に送って」→ `send_route_to_car`（まず dry-run → 内容確認 → `confirm=true`）

### `send_route_to_car` の流れ（安全設計）

1. 目的地を解決（`destination_query` を地名/住所でジオコード、または座標を逆ジオコード）。
   - 座標指定の既定（`auto`）は外部ジオコーダ（Nominatim）優先、失敗時のみ Porsche 充電 POI DB
     （市区町村は正しいが番地は最寄り充電器のもの）。
   - **最終目的地は住所トークン完備が必須**。座標＋名前だけの生ピンは `GUIDANCE_START` が
     **424 Failed Dependency** を返す（FINDINGS §13.6）。住所解決に失敗したら送信前に止まる。
2. `ROUTE_CALCULATE` を実行（計算のみ。充電ストップの座標・運用者・出力・UUID を取得）。
   - 充電プランナーの必須パラメータ（`currentChargeInSoC` / `minChargeAt*`）を自動付与。
     無いと **400 `45F01`**（FINDINGS §13.5）。SoC は車両のライブ値を既定で使用。
3. `GUIDANCE_START` ペイロードを組み立て、**`confirm=false`（既定）なら要約（`speech`）と
   `plan_token` を返すだけで送信しない**。
4. 内容を確認のうえ `confirm=true`＋`plan_token`（15 分有効、同じ車・同じ目的地のみ）で呼ぶと、純正アプリと同順（`ROUTE_CALCULATE`→`GUIDANCE_START`）で
   実車のナビへ送信。成功応答は `result: "PERFORMED"`。

## 実車書き込みに関する注意

- `send_route_to_car` の `confirm=true` は **本物の車のナビに経由地・目的地を書き込む**。
  走行中・他人が運転中などの状況に注意。送信前に必ず dry-run の要約を確認すること。
- 送信できるのは目的地・充電経由地・回避/充電の制約まで。任意の消費量・充電時間を車に
  強制する口は無い（充電量/時間は車/プランナー側が計算）。

## プライバシー / コミット禁止物

このリポジトリは public。以下は `.gitignore` 済みで**絶対にコミットしない**:

- `porsche.session`（OAuth トークン）
- 実 VIN・実 GPS 座標・実 POI 名を含むダンプ（`.guidance*.json` / `.routecalc*.json` 等）

VIN はツールの出力で末尾4桁以外をマスクする。ジオコーダ（Nominatim）へのリクエストには
個人情報を載せない（User-Agent は汎用名）。

## 構成

```
porsche_connect_mcp/
  server.py      MCP サーバ本体（6 ツール）
  session.py     トークン読込・書き戻し(ファイル/Secret Manager)・接続共有・VIN マスク
  client.py      /commands POST・POI 検索の薄いラッパ（エラーを構造化）
  route.py       ROUTE_CALCULATE ペイロード組立・応答パース
  guidance.py    GUIDANCE_START ペイロード組立（充電 POI / 最終目的地エントリ）
  geocode.py     外部ジオコーダ（既定 OSM Nominatim）アダプタ
  selftest.py    オフライン自己検証（make test が実行）
Dockerfile       イメージ定義（stdio で MCP サーバ起動）
compose.yaml     開発コンテナ（ソースマウント）
compose.cloud.yaml  クラウドサンドボックス用オーバーライド
Makefile         build / up / test / shell などのショートカット
certs/           社内プロキシ / クラウドの CA 置き場（実体は非コミット）
```

## ライセンス

MIT
