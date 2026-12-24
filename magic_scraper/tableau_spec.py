"""Published Tableau views and explicit Embedding API data selections."""

import re
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, model_validator, model_serializer

from .models import Model

VIEW = re.compile(r"^/(?:t/[^/]+/)?views/([^/]+)/([^/]+)/?$")


def is_view(url):
    return bool(VIEW.fullmatch(urlsplit(url).path))


class TableauFilter(Model):
    field: str = Field(min_length=1, max_length=1000)
    values: list[str] = Field(max_length=10_000)


class TableauSelectionStep(Model):
    kind: Literal["parameter", "filter"]
    name: str = Field(min_length=1, max_length=1000)


class TableauQuery(Model):
    sheet: str = Field(default="", max_length=1000)
    worksheet: str = Field(default="", max_length=1000)
    mode: Literal["summary", "underlying", "datasource"] = "summary"
    logical_table_id: str = Field(default="", max_length=2000)
    datasource_id: str = Field(default="", max_length=2000)
    filters: list[TableauFilter] = Field(default_factory=list, max_length=100)
    parameters: dict[str, str | int | float | bool] = Field(default_factory=dict, max_length=100)
    selection_order: list[TableauSelectionStep] = Field(default_factory=list, max_length=200)

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        result = handler(self)
        if not self.selection_order:
            result.pop("selection_order", None)
        return result

    @model_validator(mode="after")
    def validate_selection(self):
        if self.mode == "summary" and (self.logical_table_id or self.datasource_id):
            raise ValueError("Summary selection cannot contain a logical table or data source")
        if self.mode == "underlying" and self.datasource_id:
            raise ValueError("Worksheet underlying mode does not take a data source")
        if len({f.field for f in self.filters}) != len(self.filters):
            raise ValueError("Duplicate Tableau filter field")
        if any(not k or len(k) > 1000 or len(str(v)) > 10_000 for k, v in self.parameters.items()):
            raise ValueError("Tableau parameter exceeds name/value limits")
        if self.selection_order:
            expected = {("parameter", name) for name in self.parameters} | {
                ("filter", f.field) for f in self.filters
            }
            actual = [(step.kind, step.name) for step in self.selection_order]
            if len(set(actual)) != len(actual) or set(actual) != expected:
                raise ValueError(
                    "Tableau selection_order must contain every explicit parameter/filter exactly once"
                )
        return self


def inspect_html(discovery, html, url, parent, content_hash):
    if not is_view(url) or not any(
        s in html.lower() for s in ("tableau", "tsconfigcontainer", "vizportal-config")
    ):
        return
    from .apis import Candidate

    proof = discovery.graph.proof(url, "tableau_published_view", content_hash=content_hash)
    discovery.graph.nodes[parent].attributes.update(platform="tableau")
    op = discovery.add_api(Candidate(url), url, proof, parent)
    if op:
        op.request_shape["tableau"] = TableauQuery().model_dump()
        op.reason = "Published view; inspect workbook to select worksheets and table access."
        op.effect = "read"
