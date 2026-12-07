# Cloud Run へのデプロイ（雛形）

MCP サーバを Cloud Run で HTTP（MCP の streamable-http）として動かすための雛形。
**現段階は認証を保留し、安全側の「IAM 非公開」で載せる**構成になっている。

> ⚠️ このサーバは `send_route_to_car confirm=true` で**実車のナビに書き込める**。
> 認証層を入れずに公開 URL（`--allow-unauthenticated`）にすると、URL を知る誰もが
> 実車を操作できてしまう。公開・Google ログイン対応は次ステップで認証とセットで行う。

## 仕組み

- コンテナは同じ `Dockerfile` を使う。`MCP_TRANSPORT=streamable-http` を渡すと
  `0.0.0.0:$PORT` の `/mcp` を stateless で提供する（ローカルは既定の stdio のまま）。
- `porsche.session`（OAuth トークン）は **Secret Manager** に入れ、Cloud Run が
  `/secrets/porsche.session` にファイルとしてマウント。`PORSCHE_SESSION` でそこを指す。
  トークンはリポジトリにもイメージにもビルド文脈にも入らない（`.gcloudignore` で除外）。

## 前提

- `gcloud` CLI でログイン済み、対象 GCP プロジェクトに課金が有効。
- 手元に `porsche.session`（`porschecli` でログインして作成）。

## 手順

### 1. トークンを Secret Manager に登録

```bash
PROJECT=your-gcp-project ./deploy/setup-secret.sh porsche.session
```

Secret `porsche-session` を作成（既存なら新バージョン追加）し、Cloud Run の実行
サービスアカウント（既定は Compute default SA）に読取権限を付与する。別の SA を
使うときは `RUNTIME_SA=...` を付ける。トークンを更新したら同じコマンドを再実行。

### 2. デプロイ（既定 = 非公開）

```bash
PROJECT=your-gcp-project ./deploy/deploy.sh
```

`--source .` で Cloud Build がイメージを作り、Cloud Run にデプロイする。既定は
`--no-allow-unauthenticated`（IAM 非公開）。リージョン等は `REGION` / `SERVICE` /
`SECRET` で変更可（既定 `asia-northeast1` / `porsche-connect-mcp` / `porsche-session`）。

### 3. 非公開のまま使う（ローカルからトンネル）

```bash
gcloud run services proxy porsche-connect-mcp --project your-gcp-project \
  --region asia-northeast1 --port 8080
```

`gcloud` があなたの Google 認証でトンネルを張り、`http://localhost:8080/mcp` が
Cloud Run の MCP に繋がる。これをローカルの MCP クライアントに向ければよい。
（この方式は gcloud を動かせる PC 向け。iPhone の Claude からは使えない。）

## 既知の注意点（要確認）

- **リフレッシュトークンのローテーション**: Secret は読取専用マウントなので、
  サーバがトークンを更新しても Secret Manager には書き戻さない。アクセストークンは
  リクエストごとに保存済みのリフレッシュトークンから更新する。もし Porsche の
  認証基盤が**リフレッシュトークンを使用時に入れ替える（ローテーション）**方式だと、
  保存済みのものが一度で失効し、以後の呼び出しが失敗し得る。初回デプロイ後、時間を
  おいて複数回呼べるか確認すること。ダメなら更新トークンを Secret に書き戻す仕組みが要る。
- **コールドスタート**: スケールゼロから起動するので初回応答は数秒かかることがある。
- 実車への実送信テストは引き続きユーザ承認のうえで行う。

## 次ステップ（保留中）：公開＋Google ログイン

iPhone の Claude からカスタムコネクタとして使うには、公開 HTTPS(443) URL ＋
OAuth 2.1（DCR / discovery / S256 対応）の認証層が要る。Google ログインを IdP にし、
**自分のアカウントだけ許可**する。方式（マネージド provider / 自前 OAuth プロキシ /
Google 直結）は未決定。決まったら `ALLOW_UNAUTH=true` と認証層をセットで導入する。
