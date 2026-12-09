# porsche-connect-mcp

[English](README.md) | **日本語**

> **⚠️ 免責事項（Disclaimer）**
>
> - **非公式ツール**です。Porsche AG およびその関連会社とは**無関係で、提携も承認も受けていません**。
>   「Porsche」「Porsche Connect」「Taycan」などの名称は各権利者の商標で、ここでは対象サービスを
>   説明するためだけに使っています（ロゴ・ブランド表記は使いません）。
> - **無保証**です（[LICENSE](LICENSE) 参照）。利用は**各自の責任**で、**自分の Porsche アカウント**と
>   **自分でデプロイした環境**だけで使ってください。
> - このツールは**実車のナビに書き込む操作**（`send_route_to_car`）を含みます。誤送信・走行中の操作・
>   API 仕様変更による誤動作などのリスクを理解したうえで使ってください。
> - 非公開 API の解析に基づくため、予告なく動かなくなる可能性があります。利用規約への適合は各自で判断してください。

Porsche Connect（新 API `api.ppa.porsche.com/app`）の **MCP サーバ**（非公式・個人利用向け）。
Claude などの MCP クライアントから、自分の車（作者は Taycan 4S Cross Turismo (2025) で検証）相手に

- 車両の状態確認（バッテリー・位置・レンジ）
- EV 充電プラン込みのルート計算（`ROUTE_CALCULATE`）
- 充電スポット検索
- 目的地の住所解決（外部ジオコーダ）
- **ルート＋充電プランを実車のナビへ送信（`GUIDANCE_START`、既定 dry-run）**

を呼べる。プロトコルは隣の解析レポ
[porsche-connect-api-probe の docs/FINDINGS.ja.md](https://github.com/tipo122/porsche-connect-api-probe/blob/main/docs/FINDINGS.ja.md)
で実車相手に解明・検証済み（ROUTE_CALCULATE / GUIDANCE_START / POI 検索 / 住所解決要件 §13.6）。
解析対象は My Porsche の Android アプリ（`com.porsche.one`）**v21.26.48**。

実車のナビに書き込む操作を含むので、送信系は既定 dry-run・明示確認必須にしてある。

## 動作実績（作者の実車 Taycan 4S Cross Turismo での確認, 2026-12-07）

iPhone / CarPlay の Claude（音声モード）から、**全操作を会話だけで**実行できることを実車で確認済み:

- 車両状態の読み取り（バッテリー・レンジ・位置）
- 目的地の住所解決 → 実車ナビへの送信 → 送った目的地への**実際のナビゲーション**
- 会話での目的地リファインも動作（例: ある目的地の住所を送ったあと「駐車場の方がいい」と言うだけで、駐車場の住所を用意して再送 → そのまま実ナビ）
- **CarPlay の画面からの実使用**も問題なく確認

未確認は、長距離ルートで**充電ストップが PCM に経由地として明示表示されるか**の一点のみ。

## セットアップ（Docker）

このプロジェクトは Docker で動かす。隣の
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
[`deploy/`](deploy/README.ja.md) に用意している。トークンは Secret Manager 経由、
既定は **IAM 非公開**。`MODE=connector` で **OAuth 2.1（所有者パスフレーズ）付き**で公開し、
claude.ai のカスタムコネクタ（Web / iPhone / CarPlay の音声モード）から使える。
各ツールの結果には読み上げ用の短い `speech` が付き、実車への送信は dry-run →
口頭の了承 → `confirm=true`＋`plan_token` の順でしか行えない。

## 自分でホストする（self-host が前提）

このリポジトリは**コードだけ**を公開している。共有のサーバやインスタンスは提供していない。
使う人はそれぞれ、次をすべて**自分のもの**で用意してデプロイする:

- **自分の GCP プロジェクト**（Cloud Run・Secret Manager の費用も自分持ち）
- **自分の Porsche アカウント**（`porschecli` で自分でログインして得たトークン）
- **自分の `OWNER_PASSPHRASE`**（`MODE=connector` の所有者パスフレーズ。長くランダムなものを）

> **🚫 自分の Cloud Run の URL やパスフレーズを他人に共有しないこと。**
> URL＋パスフレーズを渡すのは、**自分の車のナビ操作と位置情報を他人に渡すのと同じ**。
> 作者が動かしているインスタンスの URL・パスフレーズも公開しないし、共有もしない。
> issue・スクリーンショット・ログに貼るときも、URL・プロジェクト ID・VIN・位置情報は伏せること。

手順は [`deploy/README.ja.md`](deploy/README.ja.md) を参照。

## ツール一覧

| ツール | 種別 | 説明 |
|---|---|---|
| `list_vehicles` | 読取 | アカウントの車両一覧（VIN はマスク表示） |
| `vehicle_status` | 読取 | バッテリー残量・位置・レンジ・capability |
| `calculate_route` | 読取 | `ROUTE_CALCULATE`。ルート＋充電ストップを計算（車には送らない） |
| `search_charging` | 読取 | 充電 POI 検索（`perimeter`＝地点周辺 / `path`＝ルート沿い） |
| `resolve_destination` | 読取 | 地名/住所↔座標を外部ジオコーダで解決し GUIDANCE 用トークンを生成 |
| `send_route_to_car` | **書込** | `ROUTE_CALCULATE`→`GUIDANCE_START`。**既定 dry-run**、`confirm=true` で実送信 |
| `vehicle_details` | 読取 | 施錠、開いているドア/窓/トランク、パーキングブレーキ、エアコン（作動状態・設定温度・外気温）、充電（状態・出力・目標%）、タイヤ空気圧、警告灯、点検時期、出発タイマー（保存地点は返さない） |
| `set_climate` | **書込** | エアコンの開始/停止。設定温度（車の許容範囲を確認）と座席ゾーン。頼まれたら**即送信**（無害・取り消し可能） |
| `set_charging` | **書込** | 即時充電の開始/停止、充電目標（25〜100%）の設定。**2 段階**（`confirm=false` で確認 → `confirm=true`＋`action_token` で送信） |
| `lock_car` | **書込** | 車をロック。2 段階。**解錠ツールは無い** |
| `honk_flash` | **書込** | ライト点滅（`honk=true` でホーンも）で車を探す。2 段階 |

各ツールには MCP のツール注釈（`title` / `annotations`）を付けてある。読取系 6 つは
`readOnlyHint: true`・`destructiveHint: false`。車に書き込むツールは `readOnlyHint: false` で、確認ステップが
必要なもの（`send_route_to_car`・`set_charging`・`lock_car`・`honk_flash`）は `destructiveHint: true`、
`set_climate` は `destructiveHint: false`。クライアントはこれを見て、送信前に確認を挟める。確認トークンは
同じ車・同じ引数でのみ有効（車両操作は 5 分、ルートは 15 分）。

### 使い方の例（Claude への指示イメージ）

- 「今の充電残量とどこにいるか教えて」→ `vehicle_status`
- 「自宅からミュンヘン中心部までのルートと充電計画を出して」→ `calculate_route`
- 「そのルートを車に送って」→ `send_route_to_car`（まず dry-run → 内容確認 → `confirm=true`）
- 「箱根湯本に寄ってから名古屋駅まで」→ `send_route_to_car` に `stopover_queries` を付ける

### `send_route_to_car` の流れ（安全設計）

1. 目的地を解決（`destination_query` を地名/住所でジオコード、または座標を逆ジオコード）。
   - 地名指定の既定（`auto`）は、サーバに自分の Places API キー（`GOOGLE_PLACES_API_KEY`、
     `deploy/setup-places.sh` で作成）があれば **Google Places**（公式アプリと同じ提供元）で検索する。
     宿などの正式名と、日本の番地を含む完全な住所が取れる。キーが無い・失敗したときは
     OpenStreetMap Nominatim にフォールバック。
   - 座標指定の既定（`auto`）は外部ジオコーダ（Nominatim）優先、失敗時のみ Porsche 充電 POI DB
     （市区町村は正しいが番地は最寄り充電器のもの）。
   - **最終目的地は住所トークン完備が必須**。座標＋名前だけの生ピンは `GUIDANCE_START` が
     **424 Failed Dependency** を返す（FINDINGS §13.6）。住所解決に失敗したら送信前に止まる。
   - 経由地（`stopover_queries`、走る順に最大 5 件）も同じ方法で解決する。公式アプリの「Add stopover」と同じく、
     `ROUTE_CALCULATE` の `additionalWaypoints` に `waypointType: "stopover"` として渡す。
2. `ROUTE_CALCULATE` を実行（計算のみ。充電ストップの座標・運用者・出力・UUID を取得）。
   経由地があると、ルートの各区間は充電スポットか次の経由地で終わる。車にはその順で全地点を送る。
   - 充電プランナーの必須パラメータ（`currentChargeInSoC` / `minChargeAt*`）を自動付与。
     無いと **400 `45F01`**（FINDINGS §13.5）。SoC は車両のライブ値を既定で使用。
3. `GUIDANCE_START` ペイロードを組み立て、**`confirm=false`（既定）なら要約（`speech`）と
   `plan_token` を返すだけで送信しない**。
4. 内容を確認のうえ `confirm=true`＋`plan_token`（15 分有効、同じ車・同じ目的地・同じ経由地のみ）で呼ぶと、純正アプリと同順（`ROUTE_CALCULATE`→`GUIDANCE_START`）で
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
  server.py      MCP サーバ本体（11 ツール）
  controls.py    車両詳細と車両操作（エアコン・充電・ロック・ホーン）の検証と読み上げ文
  session.py     トークン読込・書き戻し(ファイル/Secret Manager)・接続共有・VIN マスク
  client.py      /commands POST・POI 検索の薄いラッパ（エラーを構造化）
  route.py       ROUTE_CALCULATE ペイロード組立・応答パース
  guidance.py    GUIDANCE_START ペイロード組立（充電 POI / 最終目的地エントリ）
  places.py      Google Places（New）テキスト検索アダプタ（任意・自分のキー）
  geocode.py     OpenStreetMap Nominatim アダプタ（フォールバック・逆ジオコード）
  selftest.py    オフライン自己検証（make test が実行）
Dockerfile       イメージ定義（stdio で MCP サーバ起動）
compose.yaml     開発コンテナ（ソースマウント）
compose.cloud.yaml  クラウドサンドボックス用オーバーライド
Makefile         build / up / test / shell などのショートカット
certs/           社内プロキシ / クラウドの CA 置き場（実体は非コミット）
```

## ライセンス

MIT（[LICENSE](LICENSE)）。Copyright (c) 2026 Akihiro Nishiyama。
ライセンスは作者の判断で今後変更することがある（変更前に配布されたコピーには、そのときのライセンスが適用される）。
