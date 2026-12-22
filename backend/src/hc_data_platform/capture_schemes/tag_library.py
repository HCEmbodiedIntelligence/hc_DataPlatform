"""Organization-owned names selected by published capture schemes."""

from typing import Annotated, Any

from pydantic import Field, StringConstraints, model_validator

from .common import encoded, reject
from .references import Strict, TagName


class LibraryTag(Strict):
    name: TagName


def names(db: Any, org: str) -> list[str]:
    return [
        row[0]
        for row in db.execute(
            "SELECT name FROM ingest.annotation_tag_library WHERE organization_id=%s ORDER BY name",
            (org,),
        ).fetchall()
    ]


def create(db: Any, org: str, tag: LibraryTag, actor: str) -> LibraryTag:
    db.execute(
        """INSERT INTO ingest.annotation_tag_library (organization_id,name,created_by)
           VALUES (%s,%s,%s) ON CONFLICT (organization_id,name) DO NOTHING""",
        (org, tag.name, actor),
    )
    return tag


def require_names(db: Any, org: str, selected: tuple[str, ...]) -> None:
    if not selected:
        return
    rows = db.execute(
        "SELECT name FROM ingest.annotation_tag_library WHERE organization_id=%s AND name=ANY(%s)",
        (org, list(selected)),
    ).fetchall()
    unknown = set(selected) - {row[0] for row in rows}
    if unknown:
        reject("CAPTURE_TAG_UNKNOWN", "所选标签不在当前组织的标签库中", 422, names=sorted(unknown))


class TagScheme(Strict):
    name: TagName
    description: Annotated[str, StringConstraints(strip_whitespace=True, max_length=300)] = ""
    tags: tuple[TagName, ...] = Field(min_length=1, max_length=200)
    instructions: Annotated[str, StringConstraints(strip_whitespace=True, max_length=12000)] = ""
    prompt: Annotated[str, StringConstraints(strip_whitespace=True, max_length=12000)] = ""

    @model_validator(mode="after")
    def unique_tags(self) -> "TagScheme":
        if len(self.tags) != len(set(self.tags)):
            raise ValueError("方案内标签不能重复")
        return self


def list_schemes(db: Any, org: str) -> list[TagScheme]:
    rows = db.execute(
        """SELECT name, description, tags, instructions, prompt FROM ingest.annotation_tag_schemes
           WHERE organization_id=%s ORDER BY name""",
        (org,),
    ).fetchall()
    return [
        TagScheme(
            name=row[0],
            description=row[1] or "",
            tags=tuple(row[2] or ()),
            instructions=row[3] or "",
            prompt=row[4] or "",
        )
        for row in rows
    ]


def save_scheme(db: Any, org: str, scheme: TagScheme, actor: str) -> TagScheme:
    require_names(db, org, scheme.tags)
    db.execute(
        """INSERT INTO ingest.annotation_tag_schemes
           (organization_id, name, description, tags, instructions, prompt, created_by)
           VALUES (%s, %s, %s, %s::jsonb, %s, %s, %s)
           ON CONFLICT (organization_id, name) DO UPDATE
           SET description=EXCLUDED.description,
               tags=EXCLUDED.tags,
               instructions=EXCLUDED.instructions,
               prompt=EXCLUDED.prompt,
               updated_at=now()""",
        (
            org,
            scheme.name,
            scheme.description,
            encoded(list(scheme.tags)),
            scheme.instructions,
            scheme.prompt,
            actor,
        ),
    )
    return scheme


def delete_scheme(db: Any, org: str, name: str) -> None:
    db.execute(
        "DELETE FROM ingest.annotation_tag_schemes WHERE organization_id=%s AND name=%s",
        (org, name),
    )
