# Imprimante par mail

L'app relève une boîte mail réservée à l'imprimante et imprime les pièces jointes qu'on y envoie. On envoie un mail avec un fichier joint, et la feuille sort. Le texte du mail ne s'imprime jamais.

## Les pièces jointes qui s'impriment

- les PDF
- les documents Word, Excel, PowerPoint, LibreOffice, RTF et texte
- les photos (JPEG, PNG, HEIC et les autres formats courants), mises à la taille d'une page A4

## Dans l'objet du mail

On peut y écrire :

- « recto verso »
- « noir et blanc »
- « 2 exemplaires » ou « x2 »

## Fonctionnement

Seuls les mails des expéditeurs autorisés s'impriment ; les autres sont ignorés, sans réponse. La signature DKIM de chaque mail est vérifiée, pour qu'on ne puisse pas se faire passer pour un expéditeur autorisé.

L'expéditeur reçoit une réponse qui dit ce qui est parti à l'impression et, le cas échéant, ce qui n'a pas pu l'être avec la raison. Si l'imprimante est éteinte, les documents attendent et sortent quand elle se rallume.

Les mails traités sont effacés de la boîte au bout de 7 jours (réglable).

Le capteur `sensor.imprimante_par_mail` donne l'état de l'app dans Home Assistant (prête, imprimante éteinte, boîte mail refusée), le dernier document imprimé et les dernières lignes du journal.

## Réglages

| Réglage | Rôle |
| --- | --- |
| Serveur mail | Serveur IMAP et SMTP de la boîte, par exemple `mail.mondomaine.fr` |
| Adresse de la boîte | L'adresse réservée à l'imprimante |
| Mot de passe | Le mot de passe de cette boîte |
| Expéditeurs autorisés | Les adresses dont les mails s'impriment |
| Imprimante | L'adresse IP de l'imprimante, par exemple `192.168.1.20` |

L'imprimante doit accepter l'impression sans pilote (AirPrint, Mopria ou IPP Everywhere), comme la plupart des imprimantes récentes.

Les réglages peuvent aussi être envoyés à l'app avec l'action `hassio.app_stdin`, en JSON :

```json
{"serveur_mail": "mail.mondomaine.fr", "adresse": "imprimante@mondomaine.fr", "mot_de_passe": "...", "expediteurs_autorises": ["moi@exemple.fr"], "imprimante": "192.168.1.20"}
```
