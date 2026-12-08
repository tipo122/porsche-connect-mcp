#!/usr/bin/env bash
# porsche-connect-mcp を Cloud Run にデプロイする（HTTP / streamable-http）。
#
# 2 つのモード:
#   MODE=private（既定）: IAM 非公開。認証は Cloud Run IAM のみ。
#       `gcloud run services proxy` でトンネルして手元の MCP クライアントから使う。
#   MODE=connector     : claude.ai カスタムコネクタ用。URL を公開（IAM 認証なし）し、
#       アプリ層の OAuth 2.1（DCR + PKCE、所有者パスフレーズでログイン）で守る。
#       先に ./deploy/setup-oauth.sh で oauth-signing-key / owner-passphrase を作ること。
#       OAuth なしでの公開はしない（サーバも PUBLIC_URL 無しでは OAuth を有効にしない）。
#
# 使い方:
#   PROJECT=my-gcp-project ./deploy/deploy.sh                    # private
#   PROJECT=my-gcp-project MODE=connector ./deploy/deploy.sh     # claude.ai 用
#
# 環境変数:
#   PROJECT        (必須) GCP プロジェクト ID
#   MODE           (任意) private | connector。既定: private
#   REGION         (任意) 既定: asia-northeast1
#   SERVICE        (任意) 既定: porsche-connect-mcp
#   SECRET         (任意) Porsche トークンの Secret 名。既定: porsche-session
#   PUBLIC_URL     (任意) connector 時の公開 URL。既定は Cloud Run の決定的 URL
#                  https://<SERVICE>-<PROJECT_NUMBER>.<REGION>.run.app
#   SPEECH_LANG    (任意) 読み上げ要約の言語 ja | en。既定: ja
#   MIN_INSTANCES  (任意) 既定 0（スケールゼロ）。1 にするとコールドスタート無し（常時課金）
#   PLACES_SECRET  (任意) Google Places API キーの Secret 名。既定: google-places-key
#                  存在すれば GOOGLE_PLACES_API_KEY として注入（目的地の地名検索を
#                  公式アプリと同じ Google Places で行う）。無ければ OpenStreetMap。
#                  作成は ./deploy/setup-places.sh
#   RUNTIME_SA     (任意) Cloud Run の実行 SA（setup-*.sh と同じものを指定）。
#                  未指定なら Compute default SA（新しいプロジェクトでは存在しないことがある）
set -euo pipefail

PROJECT="${PROJECT:?set PROJECT=<gcp-project-id>}"
MODE="${MODE:-private}"
REGION="${REGION:-asia-northeast1}"
SERVICE="${SERVICE:-porsche-connect-mcp}"
SECRET="${SECRET:-porsche-session}"
SPEECH_LANG="${SPEECH_LANG:-ja}"
MIN_INSTANCES="${MIN_INSTANCES:-0}"
PLACES_SECRET="${PLACES_SECRET:-google-places-key}"
SECRET_RESOURCE="projects/$PROJECT/secrets/$SECRET"

if [ -n "${ALLOW_UNAUTH:-}" ]; then
  echo "ERROR: ALLOW_UNAUTH は廃止。公開は MODE=connector（OAuth 必須）で行う。" >&2
  exit 1
fi

gcloud services enable run.googleapis.com cloudbuild.googleapis.com \
  artifactregistry.googleapis.com secretmanager.googleapis.com --project "$PROJECT" >/dev/null

ENV_VARS="MCP_TRANSPORT=streamable-http,PORSCHE_SECRET=$SECRET_RESOURCE,SPEECH_LANG=$SPEECH_LANG"
case "$MODE" in
  private)
    AUTH_FLAG="--no-allow-unauthenticated"
    SECRET_LIST=""
    ;;
  connector)
    for S in oauth-signing-key owner-passphrase; do
      if ! gcloud secrets describe "$S" --project "$PROJECT" >/dev/null 2>&1; then
        echo "ERROR: Secret $S が無い。先に PROJECT=$PROJECT ./deploy/setup-oauth.sh を実行。" >&2
        exit 1
      fi
    done
    if [ -z "${PUBLIC_URL:-}" ]; then
      PNUM="$(gcloud projects describe "$PROJECT" --format='value(projectNumber)')"
      PUBLIC_URL="https://${SERVICE}-${PNUM}.${REGION}.run.app"
    fi
    ENV_VARS="$ENV_VARS,PUBLIC_URL=$PUBLIC_URL"
    AUTH_FLAG="--allow-unauthenticated"
    # OAuth の鍵とパスフレーズは環境変数として Secret Manager から注入（イメージ・リポに置かない）。
    SECRET_LIST="OAUTH_SIGNING_KEY=oauth-signing-key:latest,OWNER_PASSPHRASE=owner-passphrase:latest"
    ;;
  *)
    echo "ERROR: MODE は private か connector" >&2; exit 1 ;;
esac

# Google Places キー（任意）。Secret があれば注入、無ければ OpenStreetMap だけで動く。
if gcloud secrets describe "$PLACES_SECRET" --project "$PROJECT" >/dev/null 2>&1; then
  SECRET_LIST="${SECRET_LIST:+$SECRET_LIST,}GOOGLE_PLACES_API_KEY=$PLACES_SECRET:latest"
  echo "[deploy] Google Places: 有効（Secret $PLACES_SECRET）"
else
  echo "[deploy] Google Places: 無効（Secret $PLACES_SECRET なし。地名検索は OpenStreetMap）"
fi
if [ -n "$SECRET_LIST" ]; then
  SECRET_FLAGS=(--set-secrets "$SECRET_LIST")
else
  SECRET_FLAGS=(--clear-secrets)
fi

echo "[deploy] $SERVICE -> $REGION (project=$PROJECT, mode=$MODE)"
gcloud run deploy "$SERVICE" \
  --source . \
  --project "$PROJECT" \
  --region "$REGION" \
  --port 8080 \
  --cpu 1 --memory 512Mi \
  --min-instances "$MIN_INSTANCES" \
  --max-instances 1 \
  --timeout 300 \
  ${RUNTIME_SA:+--service-account "$RUNTIME_SA"} \
  --set-env-vars "$ENV_VARS" \
  "${SECRET_FLAGS[@]}" \
  $AUTH_FLAG
# Porsche トークンはファイルマウントせず、サーバが Secret Manager API で直接読み書きする
# （更新されたトークンを新バージョンとして書き戻すため）。
# --max-instances 1: 複数インスタンスが同じリフレッシュトークンで同時に更新しないように。
#   また OAuth の認可コード使い捨て判定と、ログイン失敗回数のロックもプロセス内で持つ。

URL="$(gcloud run services describe "$SERVICE" --project "$PROJECT" --region "$REGION" \
  --format='value(status.url)')"
echo "[deploy] done. URL: $URL"
if [ "$MODE" = "connector" ]; then
  if [ "$URL" != "$PUBLIC_URL" ]; then
    echo "WARNING: 実際の URL ($URL) と PUBLIC_URL ($PUBLIC_URL) が違う。" >&2
    echo "         claude.ai には PUBLIC_URL 側を登録するか、PUBLIC_URL=$URL で再デプロイ。" >&2
  fi
  echo "[deploy] claude.ai のカスタムコネクタに登録する URL: $PUBLIC_URL/mcp"
  echo "[deploy] 確認: curl -si $PUBLIC_URL/mcp -X POST | head -5   # 401 + WWW-Authenticate が返れば OK"
else
  echo "[deploy] MCP endpoint は <URL>/mcp（IAM 非公開）。"
  echo "[deploy] 使うには: gcloud run services proxy $SERVICE --project $PROJECT --region $REGION --port 8080"
fi
