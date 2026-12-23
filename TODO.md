# TODO

Deferred work, with the reason and what would reopen it.

## Telegram crew commands against a remote CLK API

The bot's crew commands and notices read files on the computer it runs on, so
they are refused when the API is on another computer (see
[docs/TELEGRAM.md](docs/TELEGRAM.md)).

Deferred because the refusal is the smaller correct fix. The API has crew
endpoints for bearings, ahoy, mode and the task list, but none for the wake
queue, so notices would still need local files.

Reopen when someone needs crew features from the two-container setup. That
needs a crew client in the bot and an endpoint for wake notices.
