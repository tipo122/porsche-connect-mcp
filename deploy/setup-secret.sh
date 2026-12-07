#!/usr/bin/env bash
# porsche.session を Google Secret Manager に登録/更新する。
# トークンはリポジトリにもイメージにも置かず、ここで Secret として投入する。
#
# 使い方:
#   PROJECT=my-gcp-project ./deploy/setup-secret.sh [path/to/porsche.session]
#
# 環境変数:
#   PROJECT  (必須) GCP プロジェクト ID
#   SECRET   (任意) Secret 名。既定: porsche-session
set -euo pipefail

PROJECT="${PROJECT:?set PROJECT=<gcp-project-id>}"
SECRET="${SECRET:-porsche-session}"
SESSION_FILE="${1:-porsche.session}"

if [ ! -f "$SESSION_FILE" ]; then
  echo "ERROR: session file not found: $SESSION_FILE" >&2
  echo "  porschecli で一度ログインして porsche.session を用意してください。" >&2
  exit 1
fi

gcloud services enable secretmanager.googleapis.com --project "$PROJECT" >/dev/null

if gcloud secrets describe "$SECRET" --project "$PROJECT" >/dev/null 2>&1; then
  echo "[secret] adding new version to $SECRET"
  gcloud secrets versions add "$SECRET" --project "$PROJECT" --data-file="$SESSION_FILE"
else
  echo "[secret] creating $SECRET"
  gcloud secrets create "$SECRET" --project "$PROJECT" \
    --replication-policy=automatic --data-file="$SESSION_FILE"
fi
# Cloud Run の実行サービスアカウント（既定は Compute default SA）に、この Secret に
# 限定して権限を付与する。別の SA を使う場合は RUNTIME_SA を指定。
#   secretAccessor        : 最新トークンの読み取り
#   secretVersionManager  : 更新トークンの書き戻し(新バージョン追加)と古いバージョンの破棄
PNUM="$(gcloud projects describe "$PROJECT" --format='value(projectNumber)')"
RUNTIME_SA="${RUNTIME_SA:-${PNUM}-compute@developer.gserviceaccount.com}"
for ROLE in roles/secretmanager.secretAccessor roles/secretmanager.secretVersionManager; do
  echo "[secret] granting $ROLE to $RUNTIME_SA"
  gcloud secrets add-iam-policy-binding "$SECRET" --project "$PROJECT" \
    --member="serviceAccount:$RUNTIME_SA" \
    --role="$ROLE" >/dev/null
done

echo "[secret] done: projects/$PROJECT/secrets/$SECRET (latest)"
