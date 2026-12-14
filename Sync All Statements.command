#!/bin/bash
cd "$(dirname "$0")"
grep -v 'PYTHONWARNINGS=' ~/.zshrc > ~/.zshrc.tmp && echo 'export PYTHONWARNINGS="ignore:You are using a Python version 3.9,ignore:You are using a non-supported Python version,ignore:urllib3 v2 only supports OpenSSL"' >> ~/.zshrc.tmp && mv ~/.zshrc.tmp ~/.zshrc && source ~/.zshrc

echo "=================================================="
echo "1/3 Syncing Gmail PDF Attachments..."
echo "=================================================="
python3 sync_statements.py

echo ""
echo "=================================================="
echo "2/3 Downloading Bank & Utility Portals..."
echo "=================================================="
python3 download_portals.py

echo ""
echo "=================================================="
echo "3/3 Verifying All Accounts (test_parser.py)..."
echo "=================================================="
python3 test_parser.py

echo ""
echo "✅ All done! Press Return to close this window."
read -r
