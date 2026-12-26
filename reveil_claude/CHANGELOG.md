# Journal des versions

## 1.0.1

Quand GitHub refusait la clé une seule fois (code 401, 403 ou 404), l'app ne lançait plus rien tant que personne n'intervenait. Elle revérifie maintenant la clé toutes les heures. À l'heure prévue, elle essaie l'action même si la dernière vérification a échoué, puis recommence toutes les trois minutes jusqu'à la fin de la fenêtre de 20 minutes. Le journal donne la réponse de GitHub, et un lancement réussi lève le refus affiché.

## 1.0.0

Première version : action GitHub lancée à heure fixe et suivie jusqu'à sa fin, réveil d'une tâche planifiée de Claude quand une liste reçoit une demande (attente, pauses, plafond du jour, deux réveils au plus par demande), état dans le capteur « Réveil de Claude ».
