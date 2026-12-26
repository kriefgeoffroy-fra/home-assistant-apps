# Réveil de Claude

Une tâche planifiée de Claude qui passe à heure fixe ouvre une session même quand il n'y a rien à faire. Cette app fait le guet à sa place, depuis Home Assistant, et ne la réveille que quand il y a du travail.

Elle sait faire deux choses, chacune facultative :

- lancer une action GitHub à heure fixe, chaque jour, sans attendre le planificateur de GitHub, qui prend parfois des heures de retard ;
- réveiller une tâche planifiée de Claude quand une liste de tâches de Home Assistant reçoit une demande. Elle attend que la liste ne bouge plus pendant quelques minutes, pour grouper les demandes, puis appuie sur le bouton d'appel de la tâche.

## Les deux clés

Elles se saisissent dans l'onglet Configuration de l'app, et nulle part ailleurs : l'app refuse de les recevoir par l'entrée standard. Elles ne s'écrivent dans aucun journal et ne partent que vers GitHub et vers Anthropic.

### La clé GitHub

Un jeton à grain fin (fine-grained), limité au seul dépôt de l'action, avec un seul droit : « Actions », en lecture et écriture. Ce lien pré-remplit le formulaire (nom, durée d'un an, droit Actions) ; il reste à choisir le dépôt dans « Repository access », « Only select repositories » :

https://github.com/settings/personal-access-tokens/new?name=R%C3%A9veil+de+Claude&expires_in=366&actions=write

L'app vérifie la clé une fois par jour et note sa date d'expiration dans son capteur. Si GitHub refuse la clé, l'app la revérifie toutes les heures : il peut refuser un moment une clé valable, par exemple quand il limite les demandes. À l'heure de l'action, l'app essaie quand même, puis recommence toutes les trois minutes.

### La clé Claude

Sur la page des tâches planifiées de Claude (claude.ai/code/routines), ouvrir la tâche, la modifier, ajouter un déclencheur « API » avec le bouton « + », puis générer le jeton. Il ne s'affiche qu'une fois. L'adresse affichée au même endroit, qui finit par `/fire`, va dans le réglage « Adresse de la tâche de Claude ». Le jeton prend effet tout de suite : inutile d'enregistrer la tâche.

## Réglages

| Réglage | Rôle |
| --- | --- |
| Dépôt GitHub | Le dépôt de l'action, `propriétaire/dépôt` |
| Action GitHub | Le nom du fichier de l'action, par exemple `nuit.yml` |
| Entrées de l'action | Une ligne par entrée, `nom=valeur` |
| Heure de l'action | `HH:MM`, à l'heure de Home Assistant. L'action peut encore partir dans les 20 minutes qui suivent (redémarrage, panne de réseau, refus passager de GitHub), une seule fois par jour |
| Adresse de la tâche de Claude | L'adresse du bouton d'appel, `https://api.anthropic.com/v1/claude_code/routines/trig_.../fire` |
| Liste à surveiller | La liste de tâches, par exemple `todo.demandes` |
| Pauses | Plages `HH:MM-HH:MM` sans réveil, par exemple autour du passage programmé de la tâche, qui traite déjà la liste |
| Attente avant le réveil | Minutes sans nouvelle demande avant de réveiller Claude (2 par défaut) |
| Réveils par jour au plus | 10 par défaut |

Les réglages autres que les clés peuvent aussi être envoyés à l'app avec l'action `hassio.app_stdin`, en JSON :

```json
{"depot_github": "proprietaire/depot", "action_github": "nuit.yml", "entrees_action": ["mode=auto"], "heure_action": "06:00", "adresse_claude": "https://api.anthropic.com/v1/claude_code/routines/trig_.../fire", "liste": "todo.demandes", "pauses": ["07:00-08:00"]}
```

Trois commandes passent par le même chemin : `{"commande": "verifier"}` revérifie la clé GitHub, `{"commande": "lancer_action"}` lance l'action tout de suite (le lancement du jour reste dû), `{"commande": "reveiller"}` réveille la tâche tout de suite.

## Ce que reçoit la tâche de Claude

Le réveil envoie un court texte, que la session reçoit dans un bloc `routine-fire-payload` :

> Réveil par Home Assistant (app Réveil de Claude). Demandes à traiter, par identifiant : 01ab..., 02cd....

Il ne contient que les identifiants des demandes, pas leur texte. La consigne de la tâche doit dire quoi en faire : par exemple ne traiter que ces demandes-là, les autres étant peut-être en cours dans une autre session.

Une demande déclenche deux réveils au plus : le premier, puis un second trois quarts d'heure plus tard si elle est toujours dans la liste. Ensuite, elle attend le passage programmé de la tâche. Deux réveils sont espacés de cinq minutes au moins. Quand Anthropic demande de ralentir, l'app attend le délai indiqué.

## Le capteur

`sensor.reveil_de_claude` donne l'état de l'app (prête, clés à saisir, clé refusée, réglages incomplets) et, en attributs, la prochaine action, le résultat de la dernière, l'expiration de la clé GitHub, le dernier réveil et sa session, les demandes en attente, la pause en cours et les dernières lignes du journal.
