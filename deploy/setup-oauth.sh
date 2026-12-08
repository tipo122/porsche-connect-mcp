#!/usr/bin/env bash
# claude.ai カスタムコネクタ用の OAuth シークレットを Secret Manager に作る。
#
#   oauth-signing-key  : トークン署名鍵（ランダム 48 バイト）。作り直すと全トークン失効＝再接続が必要。
#   owner-passphrase   : コネクタ接続時のログイン画面で入力する所有者パスフレーズ。
#
# 使い方:
#   PROJECT=my-gcp-project ./deploy/setup-oauth.sh
#
# パスフレーズ:
#   端末から実行すると入力を求める（表示しない。12 文字以上）。
#   非対話（または空入力）なら 32 文字のランダム値を生成して保存し、画面には出さない。
#   確認: gcloud secrets versions access latest --secret owner-passphrase --project "$PROJECT"
#
# 既存の Secret は上書きしない（ROTATE_KEY=true / ROTATE_PASSPHRASE=true で新バージョン追加）。
#
# 環境変数:
#   PROJECT      (必須) GCP プロジェクト ID
#   RUNTIME_SA   (任意) Cloud Run の実行 SA。既定は Compute default SA
set -euo pipefail

PROJECT="${PROJECT:?set PROJECT=<gcp-project-id>}"
KEY_SECRET="${KEY_SECRET:-oauth-signing-key}"
PASS_SECRET="${PASS_SECRET:-owner-passphrase}"

gcloud services enable secretmanager.googleapis.com --project "$PROJECT" >/dev/null

exists() { gcloud secrets describe "$1" --project "$PROJECT" >/dev/null 2>&1; }

put() {  # put <secret> : 値は stdin から（コマンドライン引数やファイルに残さない）
  if exists "$1"; then
    gcloud secrets versions add "$1" --project "$PROJECT" --data-file=- >/dev/null
  else
    gcloud secrets create "$1" --project "$PROJECT" --replication-policy=automatic --data-file=- >/dev/null
  fi
}

if exists "$KEY_SECRET" && [ "${ROTATE_KEY:-false}" != "true" ]; then
  echo "[oauth] $KEY_SECRET は既存（そのまま使う）"
else
  openssl rand -base64 48 | tr -d '\n' | put "$KEY_SECRET"
  echo "[oauth] $KEY_SECRET を作成/更新"
fi

if exists "$PASS_SECRET" && [ "${ROTATE_PASSPHRASE:-false}" != "true" ]; then
  echo "[oauth] $PASS_SECRET は既存（そのまま使う）"
else
  PASS=""
  if [ -t 0 ]; then
    read -r -s -p "所有者パスフレーズ（12文字以上、空なら自動生成）: " PASS; echo
  fi
  if [ -z "$PASS" ]; then
    PASS="$(openssl rand -base64 32 | tr -d '/+=\n' | cut -c1-32)"
    echo "[oauth] パスフレーズを自動生成しました（表示しません）。確認:"
    echo "        gcloud secrets versions access latest --secret $PASS_SECRET --project $PROJECT"
  elif [ "${#PASS}" -lt 12 ]; then
    echo "ERROR: 12 文字以上にしてください" >&2; exit 1
  fi
  printf '%s' "$PASS" | put "$PASS_SECRET"
  unset PASS
  echo "[oauth] $PASS_SECRET を作成/更新"
fi

PNUM="$(gcloud projects describe "$PROJECT" --format='value(projectNumber)')"
RUNTIME_SA="${RUNTIME_SA:-${PNUM}-compute@developer.gserviceaccount.com}"
for S in "$KEY_SECRET" "$PASS_SECRET"; do
  gcloud secrets add-iam-policy-binding "$S" --project "$PROJECT" \
    --member="serviceAccount:$RUNTIME_SA" --role=roles/secretmanager.secretAccessor >/dev/null
done
echo "[oauth] done（$RUNTIME_SA に secretAccessor を付与）"
