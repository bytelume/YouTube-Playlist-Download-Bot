cat > start.sh <<'EOF'
#!/bin/bash
cd "$(dirname "$0")"
source .venv/bin/activate
pkill -f "python main.py" 2>/dev/null
nohup python main.py > run.out 2>&1 &
echo "✅ البوت يعمل في الخلفية"
EOF
chmod +x start.sh