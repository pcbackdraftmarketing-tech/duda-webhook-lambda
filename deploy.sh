#!/bin/bash
# =============================================================================
# Deploy Duda Webhook Server to AWS Lambda
# =============================================================================
# Prerequisites:
#   - AWS CLI installed and configured (aws configure)
#   - Python 3.12 installed
#   - IAM user with Lambda + API Gateway permissions
#
# Usage:
#   chmod +x deploy.sh
#   ./deploy.sh
# =============================================================================

set -e

# ---------- CONFIG — edit these ----------
FUNCTION_NAME="duda-webhook"
REGION="us-east-1"
RUNTIME="python3.12"
HANDLER="webhook_server.handler"   # <filename>.<mangum_variable>
TIMEOUT=60                         # seconds — must be > Claude rewrite time
MEMORY=256                         # MB
# -----------------------------------------

PACKAGE_DIR="package"
ZIP_FILE="lambda_package.zip"

echo "🧹 Cleaning old build..."
rm -rf $PACKAGE_DIR $ZIP_FILE

echo "📦 Installing dependencies..."
pip install -r requirements.txt \
    --target $PACKAGE_DIR \
    --platform manylinux2014_x86_64 \
    --python-version 3.12 \
    --only-binary=:all: \
    --upgrade \
    --quiet

echo "📋 Copying source..."
cp webhook_server.py $PACKAGE_DIR/
cp welcome_email.html $PACKAGE_DIR/
cp templates.yaml $PACKAGE_DIR/

echo "🧹 Removing pycache directories..."
find $PACKAGE_DIR -type d -name "__pycache__" -exec rm -rf {} + 2>/dev/null || true

echo "🗜️  Zipping package..."
python -c "
import zipfile, os, sys
zf = zipfile.ZipFile('$ZIP_FILE', 'w', zipfile.ZIP_DEFLATED)
for root, dirs, files in os.walk('$PACKAGE_DIR'):
    dirs[:] = [d for d in dirs if d != '__pycache__']
    for file in files:
        if not file.endswith('.pyc'):
            filepath = os.path.join(root, file)
            arcname = os.path.relpath(filepath, '$PACKAGE_DIR')
            zf.write(filepath, arcname)
zf.close()
print('Zip created successfully.')
"

echo "📁 Package size: $(du -sh $ZIP_FILE | cut -f1)"

# Check if function exists
if aws lambda get-function --function-name $FUNCTION_NAME --region $REGION > /dev/null 2>&1; then
    echo "🔄 Updating existing Lambda function..."
    aws lambda update-function-code \
        --function-name $FUNCTION_NAME \
        --zip-file fileb://$ZIP_FILE \
        --region $REGION > /dev/null

    echo "Waiting for update to complete..."
    aws lambda wait function-updated \
        --function-name $FUNCTION_NAME \
        --region $REGION

    aws lambda update-function-configuration \
        --function-name $FUNCTION_NAME \
        --timeout $TIMEOUT \
        --memory-size $MEMORY \
        --region $REGION > /dev/null
else
    echo "🆕 Creating new Lambda function..."

    # Create basic execution role if it doesn't exist
    ROLE_NAME="duda-webhook-lambda-role"
    ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text)
    ROLE_ARN="arn:aws:iam::${ACCOUNT_ID}:role/${ROLE_NAME}"

    if ! aws iam get-role --role-name $ROLE_NAME > /dev/null 2>&1; then
        echo "   Creating IAM role..."
        aws iam create-role \
            --role-name $ROLE_NAME \
            --assume-role-policy-document '{
                "Version": "2012-10-17",
                "Statement": [{
                    "Effect": "Allow",
                    "Principal": {"Service": "lambda.amazonaws.com"},
                    "Action": "sts:AssumeRole"
                }]
            }' > /dev/null

        aws iam attach-role-policy \
            --role-name $ROLE_NAME \
            --policy-arn arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole

        echo "   Waiting for role to propagate..."
        sleep 10
    fi

    aws lambda create-function \
        --function-name $FUNCTION_NAME \
        --runtime $RUNTIME \
        --role $ROLE_ARN \
        --handler $HANDLER \
        --zip-file fileb://$ZIP_FILE \
        --timeout $TIMEOUT \
        --memory-size $MEMORY \
        --region $REGION > /dev/null
fi

echo ""
echo "🌐 Setting up Function URL..."
URL_CONFIG=$(aws lambda add-permission \
    --function-name $FUNCTION_NAME \
    --statement-id allow-public \
    --action lambda:InvokeFunctionUrl \
    --principal "*" \
    --function-url-auth-type NONE \
    --region $REGION 2>/dev/null || echo "permission already exists")

FUNCTION_URL=$(aws lambda get-function-url-config \
    --function-name $FUNCTION_NAME \
    --region $REGION \
    --query FunctionUrl \
    --output text 2>/dev/null || \
    aws lambda create-function-url-config \
        --function-name $FUNCTION_NAME \
        --auth-type NONE \
        --region $REGION \
        --query FunctionUrl \
        --output text)

echo ""
echo "✅ Deployment complete!"
echo ""
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo "  Function URL:  ${FUNCTION_URL}"
echo "  Webhook URL:   ${FUNCTION_URL}webhook/duda"
echo "  Health check:  ${FUNCTION_URL}health"
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo ""
echo "⚠️  Don't forget to set environment variables in Lambda console:"
echo "   DUDA_API_USER, DUDA_API_PASS, ANTHROPIC_API_KEY"
echo ""
echo "📋 Set in Duda dashboard:"
echo "   Webhook URL → ${FUNCTION_URL}webhook/duda"
echo "   Event       → CONTENT_COLLECTION_FORM_SUBMITTED"
