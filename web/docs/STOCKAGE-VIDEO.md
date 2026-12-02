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

## Refaire, ou faire tourner la clé

Tout le côté Google tient dans `bin/provisionner_gcp.sh`, idempotent :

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

## Cloud Storage

Le pilote nécessite un bucket privé et un compte de service dédié aux archives. Le compte Drive existant porte le nom d’affichage « transcript — stockage vidéo ». Confirmer les deux adresses complètes dans le projet. Le nom d’affichage seul ne permet pas de choisir le compte.

La fédération d’identité utilise le même émetteur et le même fournisseur. Le sujet fédéré `transcript` doit avoir `roles/iam.workloadIdentityUser` sur le compte des archives. Ce compte reçoit `roles/storage.objectUser` sur le seul bucket validé. Le serveur demande un jeton de portée `devstorage.read_write` pour ce compte.

La région, la classe et le coût doivent être validés avec le Portail avant de créer le bucket. Le script proposé configure Autoclass jusqu’à Archive, l’accès uniforme, la prévention de l’accès public et sept jours de suppression douce. Pour une autre politique, adapter d’abord la configuration du pilote.

### Mettre en place

Après validation du compte, du bucket, de la région et de cette politique, un administrateur peut exécuter :

```bash
web/bin/provisionner_gcs.sh "$PROJECT" "$ARCHIVE_ACCOUNT" "$BUCKET" "$REGION"
```

Le script vérifie le compte dédié et la facturation. L’activer côté serveur demande les deux variables `EKOVIDEO_GCS_BUCKET` et `EKOVIDEO_GCS_SERVICE_ACCOUNT`. Une configuration qui tenterait d’emprunter le compte Drive pour Cloud Storage est refusée avant tout accès à Google.

Pendant le pilote, les nouveaux enregistrements continuent d’arriver dans le Drive partagé. La lecture passe par l’URL habituelle de Transcript quel que soit le fournisseur. Les fichiers d’origine d’un Drive personnel ou tiers restent en dehors du lot. Une récupération Meet explicitement demandée continue de créer sa copie dans le Drive partagé.

### Piloter une copie

Identifier les numéros de réunions professionnelles validées, puis vérifier le nombre et le poids des candidates dans l’environnement Transcript. Utiliser uniquement des numéros choisis.

```bash
python -m web.app.migration_gcs
python -m web.app.migration_gcs --job "$JOB_ID"
python -m web.app.migration_gcs --apply --job "$JOB_ID"
```

La commande sans action compte les références locales actives, complètes et hors corbeille. Avant le premier octet transféré, la copie contrôle le dossier parent dans le Drive partagé configuré, le type vidéo, la taille et la présence d’une empreinte Drive. Elle vérifie ensuite les octets et l’empreinte obtenue de Cloud Storage. Si la vidéo a été remplacée ou mise à la corbeille pendant l’opération, la référence Drive reste en place. Une copie déjà basculée est ignorée à la reprise.

Vérifier sur chaque réunion pilote la lecture et le déplacement dans la vidéo, la fiche Odoo et sa note. La table `storage_migrations` conserve l’original Drive pour le retour arrière. Une purge ultérieure exige une décision distincte, des numéros de réunion explicites et une rétention minimale de sept jours. La commande vérifie l’empreinte des deux copies et les références encore utilisées avant l’effacement.

Après validation du pilote, activer `EKOVIDEO_GCS_VIDEO_UPLOADS=1` pour orienter les nouvelles vidéos vers Cloud Storage. Les audios, la récupération Meet et les sessions Drive déjà ouvertes continuent d’utiliser Drive. Retirer cette option pour reprendre les dépôts vidéo dans Drive. Conserver les réglages du bucket tant que des réunions utilisent une copie Cloud Storage.
