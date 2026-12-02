# Stockage vidéo

> **Préparation du pilote Cloud Storage.** Le stockage actif est le Drive partagé. La section Cloud Storage décrit les paramètres du futur pilote.

Les vidéos compressées vont dans le Drive partagé **« transcript — stockage »**, dont le seul
membre est le compte de service `transcript-stockage@transcript-509912.iam.gserviceaccount.com`.
Personne ne le voit dans son Drive ; transcript est la seule porte d'entrée. En service depuis
le 28/09/2026.

## Sans clé de compte de service

Le serveur prouve qui il est par la **fédération d'identité de charge de travail** — la voie
que Google recommande hors de Google Cloud :

1. il signe un jeton de 5 minutes avec sa propre clé, née dans le volume
   (`/data/identite-google.pem`, 0600) et qui n'en sort jamais ;
2. STS le vérifie contre la moitié publique, déposée dans le fournisseur `serveur` du pool
   `transcript` (projet `transcript-509912`), et n'accepte que le sujet `transcript` ;
3. IAM Credentials rend un jeton d'une heure du compte de service, que ce sujet — et lui
   seul — a le droit d'emprunter.

La contrainte `iam.disableServiceAccountKeyCreation` reste en place : aucune clé JSON n'existe.

## Configuration du stack (rien de secret)

| Variable | Valeur |
|---|---|
| `EKOVIDEO_GCP_FOURNISSEUR` | `projects/917294492697/locations/global/workloadIdentityPools/transcript/providers/serveur` |
| `EKOVIDEO_GCP_COMPTE` | `transcript-stockage@transcript-509912.iam.gserviceaccount.com` |
| `EKOVIDEO_VIDEO_DOSSIER` | `0AHJJzO0VawJuUk9PVA` (le Drive partagé) |

Sans l'une des trois, la fonction disparaît de l'interface — rien ne casse.

## Reconfigurer le Drive partagé ou renouveler sa clé

Le script historique `bin/provisionner_gcp.sh` configure le Drive partagé. La demande de bucket et de droits Cloud Storage passe par le Portail.

```bash
gcloud auth login --enable-gdrive-access --force          # un humain, une fois
ssh server-casaos "sudo docker exec transcript python -m web.app.identite" > jwks.json
web/bin/provisionner_gcp.sh transcript-509912 jwks.json
```

**Rotation** : supprimer `/data/identite-google.pem` dans le conteneur, puis les deux
dernières commandes — le script redépose le JWKS. Entre les deux, les envois échouent
proprement (« stockage indisponible », avec le motif de Google).

**Perte du volume** = nouvelle clé au premier besoin, refusée par Google tant que le JWKS n'a
pas été redéposé : même geste.

**Retrouver le Drive** : les humains en ont été retirés (`--retirer-humains`). Pour y revenir,
console d'administration Workspace → Drive partagés → « transcript — stockage ».

## Pilote Cloud Storage

Le pilote copie uniquement des réunions professionnelles explicitement choisies. Tous les nouveaux enregistrements et les récupérations Meet continuent d’arriver dans le Drive partagé. La lecture des réunions du pilote conserve la même URL dans Transcript et la même référence dans Odoo.

### Demande au Portail

Valider la région, le coût et la transition de classe souhaitée pour les vidéos, puis déclarer le besoin dans `consumes.cloud_storage` du manifeste lorsque le contrat du Portail sera publié. Dans *Archives vidéo*, l’administrateur approuve la déclaration exacte. Le Portail prépare le bucket privé et lie l’identité fédérée de Transcript à un compte de service dédié, avec les seuls droits de lecture et de création d’objets. Confirmer ensuite l’accès de Transcript avec un objet fictif. [Contrat du Portail](https://github.com/Ekonum/ekonum-portail/pull/136)

Une fois l’accès approuvé et vérifié, renseigner `EKOVIDEO_GCS_BUCKET` et `EKOVIDEO_GCS_SERVICE_ACCOUNT` avec les références fournies. Le compte Drive existant porte le nom d’affichage « transcript — stockage vidéo ». Comparer les deux adresses complètes. Le serveur refuse d’emprunter le compte Drive pour Cloud Storage.

### Vérifier le lot

Exécuter le relevé dans l’environnement Transcript autorisé. La simulation ouvre la base en lecture seule et vérifie uniquement les métadonnées des identifiants déjà rattachés à des réunions actives, hors corbeille et dont l’envoi est terminé. Elle confirme le dossier, le Drive partagé, le type vidéo, la taille et la présence d’une empreinte Drive. Les doublons sont comptés une seule fois. Le résultat affiche le nombre de références examinées, les vidéos qualifiées, leur volume et les écarts. Une panne de Drive interrompt le relevé.

```bash
python -m web.app.migration_gcs
python -m web.app.migration_gcs --job "$JOB_ID"
```

La qualification par métadonnées ne permet pas de décider qu’une réunion est professionnelle. Retenir les numéros du lot validé avant toute copie.

### Copier et vérifier une réunion

```bash
python -m web.app.migration_gcs --apply --job "$JOB_ID"
```

Le serveur enregistre le bucket et le nom d’objet prévus avant de copier. Il vérifie la taille et l’empreinte des octets reçus par Cloud Storage. Un nouvel essai peut réutiliser la même copie vérifiée après une réponse perdue. La référence de la réunion désigne le bucket et la génération précise de l’objet. Une configuration pointant vers un autre bucket ne peut pas servir un fichier homonyme. Une modification concurrente, une mise en corbeille ou un remplacement en cours conserve la référence choisie par l’utilisateur.

Vérifier sur chaque réunion la lecture par plage, le déplacement dans le lecteur et la fiche Odoo avec sa note. Les fichiers d’origine d’un Drive personnel ou tiers restent en dehors du lot.

### Revenir à Drive

```bash
python -m web.app.migration_gcs --restore-drive --job "$JOB_ID"
```

Le retour fonctionne même si le bucket est indisponible. Il vérifie le dossier, la taille et le MD5 de l’original Drive, puis remplace la référence uniquement si la réunion utilise encore la génération concernée. L’objet GCS est conservé. Relancer le retour est sans effet si la réunion est déjà restaurée. Une nouvelle copie du même contenu peut réutiliser la génération vérifiée.

### Conservation et retrait

Le pilote conserve les deux copies et ne dispose d’aucune commande de purge. Les opérations inachevées ou sans rattachement restent identifiables dans `storage_archive_attempts`. Les générations rattachées, les originaux Drive et la date de retour figurent dans `storage_migrations`. Même avec une lecture de nouveau assurée par Drive, la suppression définitive attend le retrait des copies pilotes par le responsable de conservation. La réunion reste visible en corbeille avec le motif. Un remplacement, la suppression d’une autre réunion partageant le fichier et la récupération d’un enregistrement Drive conservent aussi les originaux référencés. Le déploiement général attend le circuit de retrait, sa preuve et son rapprochement avec ces deux journaux.

La suppression définitive réserve la réunion en corbeille avant de contacter Drive. Pendant cette opération, une restauration, un nouvel envoi ou une tentative de copie pilote sont refusés. Un premier refus explicite de Drive libère la réunion. Si la réponse se perd, la réservation survit au redémarrage. Relancer la suppression confirme l’état du fichier et termine l’opération.
