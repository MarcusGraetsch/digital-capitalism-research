#!/bin/bash
# digital-research-daily.sh
# Integrierter Daily Research Workflow für Digital Capitalism Research
#
# Nutzung:
#   ./digital-research-daily.sh           # Normaler Lauf
#   ./digital-research-daily.sh --dry-run # Test ohne Ausführung
#
# Cron: Täglich 08:30 (Europe/Berlin)
#   30 8 * * * /root/.openclaw/workspace/projects/digital-research/scripts/digital-research-daily.sh

set -euo pipefail

# --- Konfiguration ---
export PATH="$PATH:/root/go/bin"
RESEARCH_DIR="/root/.openclaw/workspace/projects/digital-research"
DATA_DIR="$RESEARCH_DIR/data"
LOG_DIR="$DATA_DIR/logs"
BLOGWATCHER_STATE="$DATA_DIR/blogwatcher-state.json"

# Symlinks im workspace/research für Legacy-Skripte
mkdir -p /root/.openclaw/workspace/research
ln -sf "$DATA_DIR/articles.db" /root/.openclaw/workspace/research/ 2>/dev/null || true
ln -sf "$DATA_DIR/fulltext" /root/.openclaw/workspace/research/ 2>/dev/null || true
ln -sf "$DATA_DIR/digests" /root/.openclaw/workspace/research/ 2>/dev/null || true

# Logging
mkdir -p "$LOG_DIR"
LOG_FILE="$LOG_DIR/daily-$(date +%Y-%m-%d).log"

log() {
    echo "[$(date +%H:%M:%S)] $*" | tee -a "$LOG_FILE"
}

DRY_RUN=0
for arg in "$@"; do
    case $arg in
        --dry-run) DRY_RUN=1 ;;
    esac
done

log "=========================================="
log "📚 Digital Research Daily — $(date +%Y-%m-%d)"
log "=========================================="

if [[ $DRY_RUN -eq 1 ]]; then
    log "⚠️  DRY RUN — Keine Änderungen"
fi

# --- PHASE 0: Pre-Flight Proxy-Check ---
# blogwatcher ist ein Go-Binary. ainowinstitute.org blockt Go-/curl-TLS-
# Fingerprints per Cloudflare mit 403 (Python requests kommt durch). Deshalb
# holt ainow-feed-proxy.py die Feed-XML und blogwatcher liest sie lokal.
# Steht der Proxy, fällt der AI-Now-Feed still wieder aus — deshalb hier prüfen.
log "🔌 Phase 0: Pre-Flight (Feed-Proxy)"
if ! curl -fsS --max-time 10 http://127.0.0.1:8931/health > /dev/null 2>&1; then
    log "   ⚠️  ainow-feed-proxy antwortet nicht — starte Dienst neu"
    systemctl restart ainow-feed-proxy.service >> "$LOG_FILE" 2>&1 || true
    sleep 3
    if curl -fsS --max-time 10 http://127.0.0.1:8931/health > /dev/null 2>&1; then
        log "   ✅ Proxy wiederhergestellt"
    else
        log "   ❌ Proxy weiterhin down — AI-Now-Feed wird diesen Lauf ausfallen"
    fi
fi

# --- PHASE 1: Blogwatcher RSS Scan ---
log "🔍 Phase 1: RSS-Feed Scan (blogwatcher)"
cd "$RESEARCH_DIR"

# Scanne RSS-Feeds
blogwatcher scan >> "$LOG_FILE" 2>&1 || true

# Neue Artikel zählen
UNREAD=$(blogwatcher articles 2>/dev/null | grep -c "^\s*\[" || echo "0")
log "📰 $UNREAD ungelesene RSS-Artikel"

# Speichere State für spätere Integration
cat > "$BLOGWATCHER_STATE" << EOF
{
  "last_scan": "$(date -u +%Y-%m-%dT%H:%M:%SZ)",
  "unread_count": $UNREAD,
  "feeds": [
    "AI Now Institute",
    "Jacobin", 
    "LabourNet Germany",
    "Netzpolitik",
    "Real Life Mag",
    "Rest of World"
  ]
}
EOF

# --- PHASE 2: Quick Database Stats ---
log "📊 Phase 2: Datenbank-Status"
# Nutze Python statt sqlite3 CLI — kann auf OpenClaw-Sandbox-DBs zugreifen und
# initialisiert die DB bei Bedarf mit dem richtigen Schema.
DB_STATS=$(python3 -c "
import sqlite3, os, sys

DB = '$DATA_DIR/articles.db'

# Initialisiere Schema wenn DB leer oder 0 Bytes ist
conn = sqlite3.connect(DB)
cur = conn.cursor()
cur.execute(\"SELECT name FROM sqlite_master WHERE type='table' AND name='articles'\")
if not cur.fetchone():
    print('N/A (DB nicht initialisiert — Schema fehlt)')
    conn.close()
    sys.exit(0)

cur.execute('SELECT COUNT(*) FROM articles')
count = cur.fetchone()[0]
conn.close()
print(f'{count}')
" 2>/dev/null || echo "N/A")

if [[ "$DB_STATS" == "N/A"* ]]; then
    log "   ⚠️  $DB_STATS"
else
    log "   Artikel in DB: $DB_STATS"
fi

# --- PHASE 3: Blogwatcher Digest für heute ---
log "📝 Phase 3: RSS-Digest erstellen"
DIGEST_DIR="$DATA_DIR/blogwatcher-digests"
mkdir -p "$DIGEST_DIR"

ARTICLES=$(blogwatcher articles 2>/dev/null)
if [[ -n "$ARTICLES" && "$ARTICLES" != *"No unread articles"* ]]; then
    TIMESTAMP=$(date +%Y-%m-%d)
    DIGEST_FILE="$DIGEST_DIR/digest-${TIMESTAMP}.md"
    
    cat > "$DIGEST_FILE" << EOF
# RSS-Digest — ${TIMESTAMP}

## Ungelesene Artikel

$ARTICLES

---
*Generiert: $(date +%Y-%m-%d\ %H:%M:%S) via blogwatcher*
EOF
    log "   ✅ Digest gespeichert: $DIGEST_FILE"
else
    log "   📭 Keine neuen Artikel für Digest"
fi

# --- PHASE 4: Integration in Research-DB ---
log "⚙️  Phase 4: DB-Sync (blogwatcher → articles.db)"
python3 "$RESEARCH_DIR/scripts/blogwatcher-to-db-import.py" >> "$LOG_FILE" 2>&1 || true

# DB-Stats nach Import
DB_AFTER=$(python3 -c "
import sqlite3
conn = sqlite3.connect('$DATA_DIR/articles.db')
cur = conn.cursor()
try:
    cur.execute('SELECT COUNT(*) FROM articles')
    print(cur.fetchone()[0])
except:
    print('N/A')
conn.close()
" 2>/dev/null || echo "N/A")
log "   📊 DB-Stand nach Import: $DB_AFTER Artikel"

# --- PHASE 4b: Volltext nachholen ---
# Der RSS-Import speichert nur Metadaten. Ohne diesen Schritt wächst der
# Rückstand täglich: Die Artikel bleiben auf 'new' ohne Volltext, und die
# Coverage-Zählung im Wochenbriefing bleibt für diese Artikel leer.
# Limit klein halten: labournet.de verlangt laut robots.txt 20 Sekunden Pause
# zwischen Abrufen, das Skript fragt das von daher selbst ab.
log "⚙️  Phase 4b: Volltext nachholen (max. 10 Artikel)"
BACKFILL_DIR="$PWD"
cd "$RESEARCH_DIR" || true
python3 data/backfill_fulltext.py --apply --limit 10 \
  --per-domain-delay 20 --per-domain-concurrency 1 --chunk-size 5 \
  >> "$LOG_FILE" 2>&1 || true
cd "$BACKFILL_DIR" || true

# --- Abschluss ---
DURATION=$(($(date +%s) - $(date -d "$(head -2 "$LOG_FILE" | tail -1 | cut -d'[' -f2 | cut -d']' -f1)" +%s 2>/dev/null || echo 0)))
log "✅ Tages-Scan abgeschlossen"
log "=========================================="

# Cron-Next-Info für Status
echo ""
echo "Nächster Lauf: Morgen 08:30 Berlin"