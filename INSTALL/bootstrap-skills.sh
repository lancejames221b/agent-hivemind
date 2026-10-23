#!/bin/bash
# hAIveMind Skills Bootstrap - Pull skills to a new machine
# Usage: curl -sL http://192.168.1.90:8900/static/bootstrap-skills.sh | bash
#    OR: bash bootstrap-skills.sh [server]

set -e

# Default server (can be overridden)
SERVER="${1:-lance-dev:8900}"

echo "=== hAIveMind Skills Bootstrap ==="
echo "Server: $SERVER"
echo

# Create vault directory
VAULT_DIR="${HOME}/.haivemind/vault"
mkdir -p "$VAULT_DIR"/{skills,configs,docs}

# Test connection
echo "🔗 Testing connection to $SERVER..."
if ! curl -sf "http://$SERVER/vault/list" > /dev/null 2>&1; then
    echo "❌ Cannot connect to http://$SERVER/vault/list"
    echo "   Make sure:"
    echo "   - Tailscale is running (tailscale status)"
    echo "   - The remote MCP server is running on lance-dev"
    echo "   - Port 8900 is accessible"
    exit 1
fi
echo "✅ Connected!"

# Download vault contents
echo
echo "📦 Downloading skills, configs, and docs..."
TMPZIP=$(mktemp /tmp/vault.XXXXXX.zip)
curl -sf "http://$SERVER/vault/download.zip" -o "$TMPZIP"

# Extract to vault directory
echo "📂 Extracting to $VAULT_DIR..."
unzip -o -q "$TMPZIP" -d "$VAULT_DIR"
rm -f "$TMPZIP"

# Count files
SKILLS=$(ls -1 "$VAULT_DIR/skills" 2>/dev/null | wc -l)
CONFIGS=$(ls -1 "$VAULT_DIR/configs" 2>/dev/null | wc -l)
DOCS=$(ls -1 "$VAULT_DIR/docs" 2>/dev/null | wc -l)

echo
echo "✅ Bootstrap complete!"
echo "   Skills:  $SKILLS files"
echo "   Configs: $CONFIGS files"
echo "   Docs:    $DOCS files"
echo "   Location: $VAULT_DIR"
echo
echo "📋 Available skills:"
ls -1 "$VAULT_DIR/skills" | sed 's/.md$//' | head -10
[ $SKILLS -gt 10 ] && echo "   ... and $((SKILLS - 10)) more"
echo
echo "💡 To sync later:"
echo "   curl http://$SERVER/vault/download.zip | funzip > vault.zip && unzip -o vault.zip -d ~/.haivemind/vault/"
echo
echo "💡 To push a skill:"
echo "   curl -X POST http://$SERVER/vault/upload/skills/my-skill.md --data-binary @my-skill.md"
