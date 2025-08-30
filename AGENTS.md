# AGENTS.md — Règles projet

## Références NORMATIVES obligatoires
- ActivityPub (W3C Recommendation): docs/activitypub/activitypub.html
- ActivityStreams 2.0 — Core: docs/activitypub/as2-core.html
- ActivityStreams 2.0 — Vocabulary: docs/activitypub/as2-vocab.html
- ActivityPub and WebFinger: docs/activitypub/activitypub-webfinger.html
- WebFinger Spec: docs/webfinger/rfc7033.html
- The ‘acct’ URI Scheme Spec: docs/webfinger/rfc7565.html

## Politique pour l'agent
- Toujours fonder toute implémentation/proposition sur ces documents.
- Citer précisément les sections (ex: “ActivityPub §6.2.1 Inbox”, MUST/SHOULD/MAY).
- Si une info n’est pas couverte par ces fichiers, **le signaler clairement** et proposer une question de clarification.
- Ne pas introduire de champs/protocoles non standard sans justification explicite et référence.

## Vérification
- Ajouter/mettre à jour des tests d’interop ; valider les contraintes MUST.
