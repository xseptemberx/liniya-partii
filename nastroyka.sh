#!/bin/bash
# Одноразовая настройка: программы, вход в GitHub, репозиторий, GitHub Pages и поддомен.
#   bash nastroyka.sh         — первичная настройка
#   bash nastroyka.sh https   — включить HTTPS, когда DNS-запись заработает
set -e
cd "$(dirname "$0")"

REPO=$(grep '^github_repo' podcast.conf | cut -d= -f2 | tr -d ' ')
SITE_URL=$(grep '^site_url' podcast.conf | cut -d= -f2 | tr -d ' ')
DOMAIN=${SITE_URL#*://}
DOMAIN=${DOMAIN%%/*}
OWNER=${REPO%%/*}

if [ "$1" = "https" ]; then
  gh api -X PUT "repos/$REPO/pages" -F https_enforced=true >/dev/null && echo "HTTPS включён: https://$DOMAIN/feed.xml"
  exit 0
fi

echo "1/4 Программы"
# Homebrew на Mac с Apple Silicon ставится в /opt/homebrew и может быть ещё не прописан в PATH
for b in /opt/homebrew/bin/brew /usr/local/bin/brew; do
  if ! command -v brew >/dev/null && [ -x "$b" ]; then eval "$("$b" shellenv)"; fi
done
if ! command -v brew >/dev/null; then
  echo "Нужен Homebrew. Установите его командой с сайта https://brew.sh и запустите этот скрипт ещё раз."
  exit 1
fi
for p in ffmpeg gh git; do command -v $p >/dev/null || brew install $p; done
python3 --version

echo "2/4 Вход в GitHub (откроется браузер — войдите как $OWNER)"
gh auth status >/dev/null 2>&1 || gh auth login --hostname github.com --git-protocol https --web
gh auth setup-git
LOGIN=$(gh api user --jq .login)
if [ "$LOGIN" != "$OWNER" ]; then
  echo "Сейчас вы вошли как $LOGIN, а репозиторий принадлежит $OWNER. Выполните: gh auth logout, затем запустите скрипт снова."
  exit 1
fi

echo "3/4 Репозиторий $REPO"
[ -d .git ] || git init -q -b main
git config user.name "$OWNER"
git config user.email "$OWNER@users.noreply.github.com"
git add -A
git commit -q -m "Первичная настройка" || true
if gh repo view "$REPO" >/dev/null 2>&1; then
  git remote get-url origin >/dev/null 2>&1 || git remote add origin "https://github.com/$REPO.git"
  git push -u origin main
else
  gh repo create "$REPO" --public --source . --remote origin --push
fi

echo "4/4 GitHub Pages и поддомен $DOMAIN"
gh api -X POST "repos/$REPO/pages" -f "source[branch]=main" -f "source[path]=/docs" >/dev/null 2>&1 \
  || echo "  (Pages уже были включены)"
gh api -X PUT "repos/$REPO/pages" -f "cname=$DOMAIN" >/dev/null

cat <<EOF

Готово. Осталось два шага вне этого компьютера:

1) DNS у september.red (для айтишника): запись CNAME, имя podcast, значение $OWNER.github.io

2) Подтвердить домен в GitHub: github.com → аватар → Settings → Pages → Add a domain → september.red.
   GitHub покажет TXT-запись — её тоже добавляет айтишник, потом нажать Verify.

Когда адрес http://$DOMAIN откроется (обычно от нескольких минут до пары часов после DNS),
выполните:  bash nastroyka.sh https
EOF
