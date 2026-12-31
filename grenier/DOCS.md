# Grenier

Chaque nuit, l'app range sur cet appareil des fichiers venus d'ailleurs, déjà chiffrés quand ils arrivent. Sa page dit où elle en est et ce qu'il y a à faire.

## La clé

À la première ouverture, la page crée une clé et montre douze mots français. Ils ne s'affichent qu'une fois et l'app ne les garde pas. Sans eux, personne ne peut lire ce qui est rangé, même avec l'appareil en main. Leur propriétaire non plus, s'il les perd : ils se notent sur papier ou dans un gestionnaire de mots de passe, jamais dans un fichier de cet appareil.

Les mots se retapent pour essayer l'ouverture, ou pour reprendre un fichier. Mieux vaut alors ouvrir la page par une adresse en https, depuis un appareil à soi.

## Réglages

Ils se donnent dans l'onglet Configuration, ou avec l'action `hassio.app_stdin`, en JSON.

| Réglage | Rôle |
| --- | --- |
| Sources | Un nom court et une adresse en https pour chacune |
| Heure du passage | `HH:MM`, à l'heure de Home Assistant (03:40 par défaut) |
| Jours gardés | 30 par défaut |
| Rappel d'essai | 90 jours par défaut, 0 pour aucun |

## Les alertes

Le téléphone est prévenu, une fois par cause et jamais la nuit : quand rien n'est arrivé depuis 36 heures, quand il en manque, quand le disque de l'appareil a un défaut, quand un essai d'ouverture a échoué ou reste à faire.

## Où c'est rangé

Sur cet appareil, dans les données de l'app. Un passage s'efface au bout des jours gardés, sauf les trois derniers. S'il manque quelque chose, ceux d'avant restent tant que cela dure : leurs jours ne recommencent à compter qu'après. Le dernier qu'un essai d'ouverture a relu reste jusqu'à l'essai suivant, quatre mois au plus avec les réglages de départ.

La sauvegarde de Home Assistant ne prend pas ces fichiers. Désinstaller l'app efface tout, et la restaurer depuis une sauvegarde aussi : elle recommence alors d'elle-même.

## Ce que l'app a le droit de faire

Au démarrage, elle prend possession de son dossier, puis continue sous un compte sans aucun droit sur l'appareil. Son profil de sécurité (`apparmor.txt`) lui laisse lire son image, écrire dans ce dossier et ouvrir des connexions. Lancer un autre programme lui est refusé. Sa page ne s'ouvre qu'aux administrateurs de Home Assistant.

La liste des mots vient du projet python-mnemonic, sous licence MIT (`rootfs/opt/grenier/mots-licence.txt`).
