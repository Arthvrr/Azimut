import os
from urllib.parse import unquote
from dotenv import load_dotenv
from supabase import create_client

load_dotenv()

DRY_RUN = True  # Passe à False uniquement après avoir vérifié la liste affichée
BUCKET = "medical_files"

supabase = create_client(os.getenv("SUPABASE_URL"), os.getenv("SUPABASE_KEY"))


def extract_path(url_or_path: str | None) -> str | None:
    if not url_or_path:
        return None
    clean = url_or_path.split("?")[0]
    marker = f"/{BUCKET}/"
    if marker in clean:
        clean = clean.split(marker, 1)[1]
    return unquote(clean).lstrip("/")


def list_all_files(prefix: str = "") -> list[str]:
    files = []
    offset = 0
    while True:
        items = supabase.storage.from_(BUCKET).list(prefix, {"limit": 100, "offset": offset})
        if not items:
            break
        for item in items:
            name = item["name"]
            full_path = f"{prefix}/{name}" if prefix else name
            if item.get("id") is None:
                # Sous-dossier (ex: les nouveaux dossiers <uuid>/)
                files.extend(list_all_files(full_path))
            elif name != ".emptyFolderPlaceholder":
                files.append(full_path)
        if len(items) < 100:
            break
        offset += 100
    return files


# 1. Récupérer tous les chemins réellement utilisés dans public.children
rows = (
    supabase.table("children")
    .select("medical_file_url, parental_auth_url, insurance_file_url")
    .execute()
    .data
    or []
)
referenced = set()
for row in rows:
    for col in ("medical_file_url", "parental_auth_url", "insurance_file_url"):
        path = extract_path(row.get(col))
        if path:
            referenced.add(path)

# 2. Comparer avec le contenu réel du bucket
all_storage_files = list_all_files()
orphans = [f for f in all_storage_files if f not in referenced]

print(f"Fichiers dans le bucket : {len(all_storage_files)}")
print(f"Fichiers référencés     : {len(referenced)}")
print(f"Orphelins à supprimer   : {len(orphans)}\n")

for f in orphans:
    print(f"  - {f}")

if not orphans:
    print("Rien à nettoyer.")
elif DRY_RUN:
    print("\nMode DRY_RUN actif : aucun fichier supprimé. Passe DRY_RUN = False pour exécuter.")
else:
    for i in range(0, len(orphans), 50):
        batch = orphans[i : i + 50]
        supabase.storage.from_(BUCKET).remove(batch)
    print(f"\n{len(orphans)} fichiers orphelins supprimés proprement.")