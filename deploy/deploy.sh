#!/usr/bin/env bash
# porsche-connect-mcp を Cloud Run にデプロイする（HTTP / streamable-http）。
#
# ★ 既定は「IAM 非公開」(--no-allow-unauthenticated)。
#   このサービスは実車のナビに書き込める send_route_to_car を持つため、
#   認証を入れないまま公開 URL にしない。非公開サービスには
#   `gcloud run services proxy` で認証付きトンネルを張って到達する（README 参照）。
#   公開 URL（iPhone の Claude からの Google ログイン等）は、認証層を入れる
#   次ステップで ALLOW_UNAUTH=true + OAuth とセットにして初めて行う。
#
# 使い方:
#   PROJECT=my-gcp-project ./deploy/deploy.sh
#
# 環境変数:
#   PROJECT       (必須) GCP プロジェクト ID
#   REGION        (任意) 既定: asia-northeast1
#   SERVICE       (任意) 既定: porsche-connect-mcp
#   SECRET        (任意) Secret 名。既定: porsche-session
#   ALLOW_UNAUTH  (任意) true で公開（--allow-unauthenticated）。既定: false
set -euo pipefail

PROJECT="${PROJECT:?set PROJECT=<gcp-project-id>}"
REGION="${REGION:-asia-northeast1}"
SERVICE="${SERVICE:-porsche-connect-mcp}"
SECRET="${SECRET:-porsche-session}"
ALLOW_UNAUTH="${ALLOW_UNAUTH:-false}"
SECRET_RESOURCE="projects/$PROJECT/secrets/$SECRET"

AUTH_FLAG="--no-allow-unauthenticated"
if [ "$ALLOW_UNAUTH" = "true" ]; then
  echo "WARNING: 公開デプロイ (--allow-unauthenticated)。認証層が無いと誰でも実車を操作できます。" >&2
  AUTH_FLAG="--allow-unauthenticated"
fi

gcloud services enable run.googleapis.com cloudbuild.googleapis.com \
  artifactregistry.googleapis.com secretmanager.googleapis.com --project "$PROJECT" >/dev/null

echo "[deploy] $SERVICE -> $REGION (project=$PROJECT, auth=$AUTH_FLAG)"
gcloud run deploy "$SERVICE" \
  --source . \
  --project "$PROJECT" \
  --region "$REGION" \
  --port 8080 \
  --cpu 1 --memory 512Mi \
  --max-instances 1 \
  --set-env-vars "MCP_TRANSPORT=streamable-http,PORSCHE_SECRET=$SECRET_RESOURCE" \
  --clear-secrets \
  $AUTH_FLAG
# トークンはファイルマウントせず、サーバが Secret Manager API で直接読み書きする
# （更新されたトークンを新バージョンとして書き戻すため）。
# --max-instances 1: 複数インスタンスが同じリフレッシュトークンで同時に更新しないように。

echo "[deploy] done. URL:"
gcloud run services describe "$SERVICE" --project "$PROJECT" --region "$REGION" \
  --format='value(status.url)'
echo "[deploy] MCP endpoint は <URL>/mcp です。"
echo "[deploy] 非公開のまま使うには: gcloud run services proxy $SERVICE --project $PROJECT --region $REGION --port 8080"
