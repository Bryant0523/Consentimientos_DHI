import os
import re
import shutil
import tempfile
from pathlib import Path, PurePosixPath


def postgres_compatible_sql(query):
    query = query.replace("?", "%s")
    query = query.replace(" LIKE %s COLLATE NOCASE", " ILIKE %s")
    query = query.replace(
        "ORDER BY nombre COLLATE NOCASE",
        "ORDER BY LOWER(nombre)",
    )
    query = re.sub(r"\bpacientes\b", "consentimientos_pacientes", query)
    query = re.sub(r"\bacudientes\b", "consentimientos_acudientes", query)
    return query.replace(
        "id INTEGER PRIMARY KEY AUTOINCREMENT",
        "id BIGSERIAL PRIMARY KEY",
    )


class ConsentStorage:
    def __init__(self, backend=None, environ=None, s3_client=None):
        self.environ = os.environ if environ is None else environ
        self.backend = (
            backend or self.environ.get("CONSENTIMIENTOS_STORAGE_BACKEND", "local")
        ).strip().lower()
        if self.backend not in {"local", "r2"}:
            raise RuntimeError(
                "CONSENTIMIENTOS_STORAGE_BACKEND debe ser 'local' o 'r2'."
            )
        self.s3_client = s3_client
        self.bucket = None
        self.prefix = self.environ.get(
            "CONSENTIMIENTOS_R2_PREFIX", "rook/consentimientos"
        ).strip("/")
        if any(part in {"", ".", ".."} for part in PurePosixPath(self.prefix).parts):
            raise RuntimeError("CONSENTIMIENTOS_R2_PREFIX no es válido.")
        self.storage_dir = None
        self.templates_dir = None

    def initialize(self, local_storage_dir, local_templates_dir, bundled_templates_dir):
        if self.backend == "local":
            self.storage_dir = Path(local_storage_dir)
            self.templates_dir = Path(local_templates_dir)
            self._create_directories()
            return self.storage_dir, self.templates_dir

        self._initialize_r2()
        cache_dir = Path(
            self.environ.get("CONSENTIMIENTOS_CACHE_DIR")
            or Path(tempfile.gettempdir()) / "rook-consentimientos"
        )
        self.storage_dir = cache_dir / "files"
        self.templates_dir = cache_dir / "templates"
        self._create_directories()

        self._download_prefix("files/", self.storage_dir)
        template_count = self._download_prefix("templates/", self.templates_dir)
        if not template_count:
            bundled_templates_dir = Path(bundled_templates_dir)
            if not bundled_templates_dir.is_dir():
                raise RuntimeError(
                    "No se encontraron plantillas DOCX para inicializar R2."
                )
            shutil.copytree(
                bundled_templates_dir,
                self.templates_dir,
                dirs_exist_ok=True,
            )
            for path in self.templates_dir.rglob("*"):
                if path.is_file():
                    self.persist_path(path)

        return self.storage_dir, self.templates_dir

    def persist_path(self, path):
        if self.backend == "local":
            return
        path = Path(path).resolve()
        key = self._object_key(path)
        with path.open("rb") as source:
            self.s3_client.put_object(
                Bucket=self.bucket,
                Key=key,
                Body=source,
            )

    def delete_path(self, path):
        if self.backend == "local":
            return
        path = Path(path).resolve()
        self.s3_client.delete_object(
            Bucket=self.bucket,
            Key=self._object_key(path),
        )

    def _initialize_r2(self):
        required = (
            "CONSENTIMIENTOS_R2_ACCOUNT_ID",
            "CONSENTIMIENTOS_R2_BUCKET",
            "CONSENTIMIENTOS_R2_ACCESS_KEY_ID",
            "CONSENTIMIENTOS_R2_SECRET_ACCESS_KEY",
        )
        missing = [key for key in required if not self.environ.get(key)]
        if missing:
            raise RuntimeError(
                "Faltan variables para el almacenamiento R2: " + ", ".join(missing)
            )

        self.bucket = self.environ["CONSENTIMIENTOS_R2_BUCKET"]
        if self.s3_client is None:
            try:
                import boto3
            except ImportError as exc:
                raise RuntimeError(
                    "El almacenamiento R2 requiere instalar la dependencia boto3."
                ) from exc

            account_id = self.environ["CONSENTIMIENTOS_R2_ACCOUNT_ID"]
            self.s3_client = boto3.client(
                "s3",
                endpoint_url=f"https://{account_id}.r2.cloudflarestorage.com",
                region_name="auto",
                aws_access_key_id=self.environ[
                    "CONSENTIMIENTOS_R2_ACCESS_KEY_ID"
                ],
                aws_secret_access_key=self.environ[
                    "CONSENTIMIENTOS_R2_SECRET_ACCESS_KEY"
                ],
            )

        from botocore.exceptions import BotoCoreError, ClientError

        try:
            self.s3_client.head_bucket(Bucket=self.bucket)
        except (BotoCoreError, ClientError) as exc:
            raise RuntimeError(
                "No se pudo acceder al bucket privado de Consentimientos en R2."
            ) from exc

    def _download_prefix(self, suffix, destination):
        prefix = self._key(suffix)
        paginator = self.s3_client.get_paginator("list_objects_v2")
        downloaded = 0
        for page in paginator.paginate(Bucket=self.bucket, Prefix=prefix):
            for item in page.get("Contents", []):
                key = item["Key"]
                if key.endswith("/"):
                    continue
                relative = key[len(prefix):]
                parts = PurePosixPath(relative).parts
                if (
                    not parts
                    or relative.startswith("/")
                    or any(part in {"", ".", ".."} for part in parts)
                    or "\\" in relative
                    or ":" in relative
                ):
                    raise RuntimeError(
                        "R2 contiene una ruta de archivo inválida para Consentimientos."
                    )

                target = Path(destination).joinpath(*parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                response = self.s3_client.get_object(
                    Bucket=self.bucket,
                    Key=key,
                )
                body = response["Body"]
                try:
                    with target.open("wb") as output:
                        shutil.copyfileobj(body, output)
                finally:
                    body.close()
                last_modified = item.get("LastModified")
                if last_modified is not None:
                    modified_at = last_modified.timestamp()
                    os.utime(target, (modified_at, modified_at))
                downloaded += 1
        return downloaded

    def _object_key(self, path):
        for root, suffix in (
            (self.storage_dir, "files/"),
            (self.templates_dir, "templates/"),
        ):
            try:
                relative = path.relative_to(Path(root).resolve())
            except ValueError:
                continue
            if any(part in {"", ".", ".."} for part in relative.parts):
                break
            return self._key(suffix + relative.as_posix())
        raise ValueError(
            "El archivo de Consentimientos está fuera de las carpetas administradas."
        )

    def _key(self, suffix):
        return f"{self.prefix}/{suffix}" if self.prefix else suffix

    def _create_directories(self):
        (self.storage_dir / "data" / "firmas").mkdir(parents=True, exist_ok=True)
        (self.storage_dir / "output").mkdir(parents=True, exist_ok=True)
        self.templates_dir.mkdir(parents=True, exist_ok=True)


storage = ConsentStorage()
