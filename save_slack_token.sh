#!/bin/zsh
# Saves the Slack bot token for the #parts-accrual reader. The token is typed hidden and
# written only to ~/.config/tunerite-accrual/slack-bot-token (readable by this Mac user only).
read -s "TOK?Paste the Slack bot token (starts with xoxb-) and press Enter: "
echo
case "$TOK" in
  xoxb-*) (umask 077 && print -r -- "$TOK" > ~/.config/tunerite-accrual/slack-bot-token) && echo "Saved." ;;
  *) echo "That doesn't look like a bot token (it should start with xoxb-). Nothing saved." ;;
esac
unset TOK
