{% load i18n %}{% autoescape off %}{% blocktranslate with username=username server=server made_on=made_on trimmed %}Your data from {{ server }}, for the account {{ username }}, made on {{ made_on }}.{% endblocktranslate %}

{% translate "This archive holds what is yours here, in files you can open with any text editor or spreadsheet. Dates are written as YYYY-MM-DD, with the time and the offset from UTC when the time is known." %}

{% translate "What each file holds" %}
{% translate "account.json: your username, e-mail address, the day you joined, your profile, and your settings, including which notifications may reach a device." %}
{% translate "films.json: every film viewing with its grade, review and visibility, the ones you took back included (they have a removed_at date), and your film watchlist." %}
{% translate "series.json: the same for series, seasons and episodes, the standings you set by hand, and your watching sessions. The standings counted from your viewings are not repeated: your viewings already say them." %}
{% translate "lists.json: the lists you made, with their entries, notes and who they are shared with, and the lists shared with you." %}
{% translate "recaps.json: the recaps of a year you made, their link and the facts each one keeps." %}
{% translate "social.json: the accounts you follow, those who follow you, those you blocked and those you muted, each by its address." %}
{% translate "interactions.json: the likes and boosts you put on posts, and the replies you wrote." %}
{% translate "connections.json: the media servers you connected, without any address or secret, and the imports you made." %}
{% translate "moderation.json: the decisions the moderators took about your account, with your appeal and its answer if you made one, and the reports you made." %}
{% translate "outbox.json: what you posted to the Fediverse, as other servers read it (ActivityPub), including what you kept to your followers or to yourself." %}
{% translate "letterboxd/: your films as the files Letterboxd imports (diary.csv, watched.csv, ratings.csv, reviews.csv, watchlist.csv), to take them to Letterboxd. Series are not in Letterboxd's format: they are only in series.json." %}
{% translate "In these files, a title or review that starts with =, + or @ has an apostrophe in front, so that a spreadsheet shows it rather than computing it. Take the apostrophe off before importing such a film, or it will not be recognised." %}

{% translate "What is not in it" %}
{% translate "Your password, your sessions, your second-step devices and codes, your account's private key, your notification subscriptions, the secrets and addresses of your media servers, the addresses you connected from, and what the moderators wrote for themselves. None of it is yours to take elsewhere, and some of it would let someone act as you." %}

{% blocktranslate count days=kept_days trimmed %}This archive can be fetched for {{ days }} day from the moment it was ready, then it is deleted. Ask for another from Settings, once a day at most.{% plural %}This archive can be fetched for {{ days }} days from the moment it was ready, then it is deleted. Ask for another from Settings, once a day at most.{% endblocktranslate %}
{% endautoescape %}
