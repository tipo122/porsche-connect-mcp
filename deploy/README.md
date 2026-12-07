# Cloud Run へのデプロイ（雛形）

MCP サーバを Cloud Run で HTTP（MCP の streamable-http）として動かすための雛形。
**現段階は認証を保留し、安全側の「IAM 非公開」で載せる**構成になっている。

> ⚠️ このサーバは `send_route_to_car confirm=true` で**実車のナビに書き込める**。
> 認証層を入れずに公開 URL（`--allow-unauthenticated`）にすると、URL を知る誰もが
> 実車を操作できてしまう。公開・Google ログイン対応は次ステップで認証とセットで行う。

## 仕組み

- コンテナは同じ `Dockerfile` を使う。`MCP_TRANSPORT=streamable-http` を渡すと
  `0.0.0.0:$PORT` の `/mcp` を stateless で提供する（ローカルは既定の stdio のまま）。
- `porsche.session`（OAuth トークン）は **Secret Manager** に置き、サーバが
  `PORSCHE_SECRET=projects/<p>/secrets/<s>` を見て **Secret Manager API で直接読み書き**する。
  認証は Cloud Run の実行サービスアカウント（メタデータサーバのトークン）で、鍵ファイルは不要。
  トークンはリポジトリにもイメージにもビルド文脈にも入らない（`.gcloudignore` で除外）。
- **トークンの書き戻し**: アクセストークンが切れるとライブラリがリフレッシュトークンで
  更新する。更新されたトークンは**新しい Secret バージョンとして保存**し、古いものは
  新しい2つを残して破棄する（Porsche がリフレッシュトークンをローテーションしても
  次回起動時に最新を読める）。更新に失敗した壊れたトークンは保存しない。
- プロセス内ではトークンをメモリに保持し接続を使い回す。同じリフレッシュトークンで
  同時更新しないよう `--max-instances 1`。

## 前提

- `gcloud` CLI でログイン済み、対象 GCP プロジェクトに課金が有効。
- **Cloud Run 専用の** `porsche.session`（下記「トークンは分けて持つ」参照）。

### トークンは分けて持つ（重要）

Cloud Run 側はトークンを更新して Secret Manager に書き戻す。手元の `porschecli` /
ローカル MCP も同じファイル由来のトークンを使うと、片方の更新でもう片方の
リフレッシュトークンが失効する（ローテーション時。再利用検知でまとめて無効化も）。
**Cloud Run 用は別途ログインした別ファイル**にし、登録後は手元で使わない:

```bash
porschecli --sessionfile porsche.cloudrun.session   # Cloud Run 専用にログイン（*.session は ignore 済み）
```

（ログインのやり直しに伴う CAPTCHA 等は手元で行う。）

## 手順

### 1. トークンを Secret Manager に登録

```bash
PROJECT=your-gcp-project ./deploy/setup-secret.sh porsche.cloudrun.session
```

Secret `porsche-session` を作成（既存なら新バージョン追加）し、Cloud Run の実行
サービスアカウント（既定は Compute default SA）に、この Secret 限定で
`secretAccessor`（読取）と `secretVersionManager`（書き戻し・古い版の破棄）を付与する。
別の SA を使うときは `RUNTIME_SA=...` を付ける。

> 再実行するのは **トークンが失効して手元で再ログインしたときだけ**。稼働中に古い
> ファイルを再登録すると、サーバが書き戻した新しいトークンより古いものが最新になる。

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

## 既知の注意点

- **ローテーションの有無は未確認**: 書き戻しで両方式に対応したが、Porsche が実際に
  ローテーションするかは実トークンの更新を観察するまで分からない。初回デプロイ後、
  1時間以上あけて複数回呼べるか、Secret のバージョンが増えるかを確認する。
- **リフレッシュトークン自体の失効**: 長期間使わない等で失効したら、手元で再ログイン →
  `setup-secret.sh` で再登録。サーバはパスワードを持たないので自動では再ログインしない。
- **書き戻し失敗時**: メモリ上のトークンで動き続け、次の呼び出し後に再保存を試みる。
  その間にインスタンスが停止すると更新分は失われる（ログに error が出る）。
- **コールドスタート**: スケールゼロから起動するので初回応答は数秒かかることがある。
- 実車への実送信テストは引き続きユーザ承認のうえで行う。

## 次ステップ（保留中）：公開＋Google ログイン

iPhone の Claude からカスタムコネクタとして使うには、公開 HTTPS(443) URL ＋
OAuth 2.1（DCR / discovery / S256 対応）の認証層が要る。Google ログインを IdP にし、
**自分のアカウントだけ許可**する。方式（マネージド provider / 自前 OAuth プロキシ /
Google 直結）は未決定。決まったら `ALLOW_UNAUTH=true` と認証層をセットで導入する。
