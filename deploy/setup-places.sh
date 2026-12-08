#!/usr/bin/env bash
# 目的地の地名検索用に Google Places API（New）を用意する（任意）。
# 公式アプリも地名検索は Google Places を使っている。キーは自分のプロジェクトで作り、
# Places API だけに制限して Secret Manager に置く（リポジトリ・イメージには置かない）。
# Places は従量課金（無料枠あり）。不要なら実行しなくてよい（OpenStreetMap で動く）。
#
# 使い方:
#   PROJECT=my-gcp-project RUNTIME_SA=<実行SA> ./deploy/setup-places.sh
#   その後 ./deploy/deploy.sh で再デプロイすると GOOGLE_PLACES_API_KEY が注入される。
#
# 環境変数:
#   PROJECT        (必須) GCP プロジェクト ID
#   PLACES_SECRET  (任意) Secret 名。既定: google-places-key
#   RUNTIME_SA     (任意) Cloud Run の実行 SA。既定は Compute default SA
set -euo pipefail

PROJECT="${PROJECT:?set PROJECT=<gcp-project-id>}"
PLACES_SECRET="${PLACES_SECRET:-google-places-key}"

gcloud services enable places.googleapis.com apikeys.googleapis.com secretmanager.googleapis.com \
  --project "$PROJECT" >/dev/null

if gcloud secrets describe "$PLACES_SECRET" --project "$PROJECT" >/dev/null 2>&1; then
  echo "[places] Secret $PLACES_SECRET は既にある。キーは作り直さない。"
else
  echo "[places] Places API 専用の API キーを作成"
  KEY_NAME="$(gcloud alpha services api-keys create --project "$PROJECT" \
    --display-name="porsche-connect-mcp places" \
    --api-target=service=places.googleapis.com \
    --format='value(response.name)' 2>/dev/null | tail -1)"
  # キー文字列は画面に出さず、そのまま Secret に流し込む。
  gcloud alpha services api-keys get-key-string "$KEY_NAME" --format='value(keyString)' \
    | tr -d '\n' \
    | gcloud secrets create "$PLACES_SECRET" --project "$PROJECT" \
        --replication-policy=automatic --data-file=-
fi

PNUM="$(gcloud projects describe "$PROJECT" --format='value(projectNumber)')"
RUNTIME_SA="${RUNTIME_SA:-${PNUM}-compute@developer.gserviceaccount.com}"
echo "[places] granting secretAccessor on $PLACES_SECRET to $RUNTIME_SA"
gcloud secrets add-iam-policy-binding "$PLACES_SECRET" --project "$PROJECT" \
  --member "serviceAccount:$RUNTIME_SA" --role roles/secretmanager.secretAccessor >/dev/null
echo "[places] done. 再デプロイ: PROJECT=$PROJECT MODE=connector ./deploy/deploy.sh"
