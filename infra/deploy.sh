#!/usr/bin/env bash
# Deploys AirIntel to AWS: the CDK stack, then the web app built against the new API URL.
# Used both from your machine and by .github/workflows/deploy-aws.yml.
#
#   ALERT_EMAIL=you@example.com bash infra/deploy.sh
#
# Needs AWS credentials (aws sso login, or OIDC in GitHub Actions), Python 3.12, Node and the AWS CLI.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
CDK_VERSION="2.1149.0"
APPROVAL="${CDK_APPROVAL:-broadening}"  # CI sets never; locally you confirm IAM changes

echo "==> Building the Lambda bundle"
bash "$ROOT/infra/build_lambda.sh"

echo "==> Deploying the stack"
cd "$ROOT/infra"
python3 -m pip install --quiet --disable-pip-version-check -r requirements.txt
npx --yes "aws-cdk@$CDK_VERSION" deploy AirIntel \
  --require-approval "$APPROVAL" \
  --outputs-file cdk-outputs.json \
  ${ALERT_EMAIL:+-c alertEmail="$ALERT_EMAIL"}

output() { python3 -c "import json,sys; print(json.load(open('cdk-outputs.json'))['AirIntel'][sys.argv[1]])" "$1"; }
API_URL="$(output ApiUrl)"
BUCKET="$(output WebAppBucketName)"
DISTRIBUTION="$(output DistributionId)"

echo "==> Building the web app against $API_URL"
cd "$ROOT/frontend"
npm ci --no-audit --no-fund
VITE_API_BASE_URL="$API_URL" npm run build

echo "==> Uploading the web app"
# Files in assets/ have a content hash in their name, so they can be cached for a year.
# Everything else (index.html, icons) must be revalidated so a deploy shows up at once.
aws s3 sync dist/assets "s3://$BUCKET/assets" --delete --cache-control "public,max-age=31536000,immutable"
aws s3 sync dist "s3://$BUCKET" --delete --exclude "assets/*" --cache-control "no-cache"
aws cloudfront create-invalidation --distribution-id "$DISTRIBUTION" --paths "/*" > /dev/null

echo "==> Smoke test"
curl -sS -f --retry 3 --retry-all-errors "$API_URL/healthz"
echo
curl -sS -f --retry 3 --retry-all-errors "$API_URL/api/aqi-risk?lat=38.9&lon=-77.0" | python3 -m json.tool | head -8

cat <<DONE

Deployed.
  API:     $API_URL
  Web app: $(output WebAppUrl)
DONE
