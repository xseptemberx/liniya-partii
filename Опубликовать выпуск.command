#!/bin/bash
# Двойной щелчок по этому файлу — публикация выпуска «Линии партии».
cd "$(dirname "$0")"
for b in /opt/homebrew/bin/brew /usr/local/bin/brew; do
  if ! command -v brew >/dev/null && [ -x "$b" ]; then eval "$("$b" shellenv)"; fi
done
clear
echo "ПУБЛИКАЦИЯ ВЫПУСКА «ЛИНИИ ПАРТИИ»"
echo
echo "Перетащите в это окно папку выпуска (например «под загрузку готовое») и нажмите Enter:"
read -r RAW
FOLDER=$(python3 -c 'import shlex,sys; print(shlex.split(sys.argv[1])[0] if sys.argv[1].strip() else "")' "$RAW")
if [ ! -d "$FOLDER" ]; then
  echo; echo "Это не папка: $RAW"; read -r -p "Enter — закрыть"; exit 1
fi

echo; echo "Проверяю выпуск…"; echo
if ! python3 publish.py "$FOLDER" --dry-run; then
  echo; echo "Исправьте то, что написано выше, и запустите ещё раз."; read -r -p "Enter — закрыть"; exit 1
fi

echo
echo "Проверьте сводку выше. Готовый mp3 с главами можно послушать в папке «dry-run»."
read -r -p "Публикуем? (да/нет): " ANSWER
case "$ANSWER" in да|Да|ДА|y|yes) ;; *) echo "Отменено, ничего не выложено."; read -r -p "Enter — закрыть"; exit 0;; esac

LOG=$(mktemp)
python3 publish.py "$FOLDER" 2>&1 | tee "$LOG"
if grep -q "уже есть" "$LOG"; then
  echo
  read -r -p "Этот выпуск уже опубликован. Заменить его новой версией? (да/нет): " ANSWER
  case "$ANSWER" in да|Да|ДА|y|yes) python3 publish.py "$FOLDER" --force ;; *) echo "Отменено.";; esac
fi
rm -f "$LOG"
echo
read -r -p "Enter — закрыть"
