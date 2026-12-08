# Cloud Run へのデプロイ

[English](README.md) | **日本語**

MCP サーバを Cloud Run で HTTP（MCP の streamable-http）として動かす。モードは 2 つ:

| MODE | 公開 | 認証 | 用途 |
|---|---|---|---|
| `private`（既定） | IAM 非公開 | Cloud Run IAM | `gcloud run services proxy` 経由で手元の MCP クライアントから |
| `connector` | URL 公開 | **アプリ層 OAuth 2.1**（DCR + PKCE、所有者パスフレーズ） | claude.ai カスタムコネクタ（Web / iPhone / CarPlay 音声モード） |

> ⚠️ このサーバは `send_route_to_car confirm=true` で**実車のナビに書き込める**。
> 公開は必ず `MODE=connector`（OAuth 付き）で行う。OAuth なしで公開する手段は用意していない。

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

- **ローテーション**: 書き戻しで両方式に対応している。ローカルではリフレッシュトークンの入れ替わりを確認済み。
  Cloud Run で更新後のトークンが Secret の新バージョンとして書き戻されるかは未確認。初回デプロイ後、
  1時間以上あけて複数回呼べるか、Secret のバージョンが増えるかを確認する。
- **リフレッシュトークン自体の失効**: 長期間使わない等で失効したら、手元で再ログイン →
  `setup-secret.sh` で再登録。サーバはパスワードを持たないので自動では再ログインしない。
- **書き戻し失敗時**: メモリ上のトークンで動き続け、次の呼び出し後に再保存を試みる。
  その間にインスタンスが停止すると更新分は失われる（ログに error が出る）。
- **コールドスタート**: スケールゼロから起動するので初回応答は数秒かかることがある。
- 実車への実送信テストは引き続きユーザ承認のうえで行う。


## claude.ai カスタムコネクタとして使う（MODE=connector）

### 認証の仕組み

claude.ai のカスタムコネクタは OAuth（Dynamic Client Registration + PKCE S256、
コールバック `https://claude.ai/api/mcp/auth_callback`）で接続する。サーバは MCP SDK の
OAuth 認可サーバ機能に、所有者専用のプロバイダ（`porsche_connect_mcp/oauth.py`）を載せている:

- `/mcp` は Bearer トークン必須。無ければ 401 ＋ `WWW-Authenticate: Bearer resource_metadata=...`。
- `/.well-known/oauth-protected-resource/mcp`・`/.well-known/oauth-authorization-server`・
  `/register`・`/authorize`・`/token` は SDK が提供。
- **登録できるリダイレクト先は claude.ai のコールバックだけ**（`OAUTH_ALLOWED_REDIRECT_URIS` で変更可）。
- `/authorize` は `/oauth/login` に飛ばし、**所有者パスフレーズ**を入れたときだけ認可コードを出す。
  5 回失敗で 15 分ロック。
- クライアント登録・認可コード・アクセス/リフレッシュトークンはすべて HMAC 署名付きで
  サーバ側に状態を持たない（スケールゼロで再起動しても接続が切れない）。
  アクセストークン 1 時間、リフレッシュトークン 90 日。
- **全トークンの失効**は署名鍵の作り直し: `ROTATE_KEY=true ./deploy/setup-oauth.sh` → 再デプロイ →
  claude.ai でコネクタを再接続。個別の失効はできない。

### 手順

```bash
PROJECT=your-gcp-project ./deploy/setup-secret.sh porsche.cloudrun.session   # Porsche トークン（上記）
PROJECT=your-gcp-project ./deploy/setup-oauth.sh                             # 署名鍵＋所有者パスフレーズ
PROJECT=your-gcp-project ./deploy/setup-places.sh                            # 任意: Google Places キー
PROJECT=your-gcp-project MODE=connector ./deploy/deploy.sh
```

`setup-places.sh` は任意。自分のプロジェクトで Places API（New）を有効にし、Places 専用に制限した
API キーを作って Secret Manager の `google-places-key` に保存する。この Secret があれば `deploy.sh` が
`GOOGLE_PLACES_API_KEY` として注入し、地名検索が公式アプリと同じ Google Places になる（宿の正式名や
日本の番地まで取れる）。Places は無料枠を超えると従量課金。無ければ OpenStreetMap で動く。

新しいプロジェクトでは Compute default SA がまだ無く、Secret の権限付与やビルドが失敗する。
専用の実行 SA を作り、3 つのスクリプトに同じ `RUNTIME_SA` を渡すのが確実（ビルドには Compute API を
有効にして default SA を作っておく）:

```bash
gcloud services enable compute.googleapis.com --project your-gcp-project
gcloud iam service-accounts create porsche-mcp-runner --project your-gcp-project
export RUNTIME_SA=porsche-mcp-runner@your-gcp-project.iam.gserviceaccount.com
```

最後に表示される `https://<service>-<project-number>.<region>.run.app/mcp` を控える
（`status.url` の `...-xx.a.run.app` も同じサービスだが、OAuth のメタデータは `PUBLIC_URL` 側で
出すので、claude.ai には `PUBLIC_URL` 側を登録する。`/healthz` は Cloud Run が予約しているため外からは 404）。
`curl -si <URL>/mcp -X POST | head -5` で 401 と `WWW-Authenticate` が返れば OK。

### claude.ai への登録（Web で 1 回だけ）

1. PC のブラウザで https://claude.ai/customize/connectors を開く（左メニューの **Customize → Connectors**）。
2. **+ Add** → **Add custom connector**。名前（例: Porsche）と URL（上の `.../mcp`）を入れる。サインイン方式は OAuth の
   **自動登録（DCR）**（既定のままでよい）。クライアント ID/シークレットは空。
3. **接続** → このサーバのログイン画面が開くので**所有者パスフレーズ**を入れて「許可する」。
4. 接続済みになったら、iPhone の Claude アプリにも同じアカウントで反映される。
   会話ごとに「＋」→ コネクタで有効になっているか確認。

（Team / Enterprise プランでは、オーナーが Organization settings → Connectors から追加する。）

### 音声モードでの使い方

- 「ミュンヘン中央駅まで、充電込みでルートを見て」→ モデルは
  `send_route_to_car`（dry-run）を呼び、`speech`（距離・充電込みの所要時間・到着時刻・
  各充電地点と時間・到着時残量）を読み上げて「送りますか？」と聞く。
- 「送って」と答えたときだけ `confirm=true`＋dry-run の `plan_token` で実車に送る。
  `plan_token` が無い・期限切れ（15 分）・目的地が変わった場合はサーバが送信を拒否する。
- `speech` の言語は `SPEECH_LANG`（既定 ja）。

### 既知の注意点（connector）

- Cloud Run の決定的 URL を `PUBLIC_URL` に使う。カスタムドメインにするなら `PUBLIC_URL=` を指定。
- 組織ポリシー（ドメイン制限付き共有）で `allUsers` を invoker にできないプロジェクトでは
  `--allow-unauthenticated` が失敗する。その場合は個人プロジェクトを使う。
- コールドスタートで初回の接続や呼び出しが数秒遅れることがある（`MIN_INSTANCES=1` で回避、常時課金）。
