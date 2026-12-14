"""The OpenAPI operations each configuration publishes (tests/test_route_axes.py).

Runs in a clean interpreter configured the way ``make contract`` is:
drf-spectacular binds a view's schema class when the view module is imported,
so the test process (configured for the suite) cannot generate the schema
itself. Reads a JSON list of ``STAPEL_BILLING`` dicts on stdin; for each,
rebuilds the URLconf under it and writes the sorted ``[path, method]`` pairs
drf-spectacular's ``SchemaGenerator`` finds, as one JSON list.
"""
import importlib
import json
import sys

_METHODS = {"get", "put", "post", "delete", "patch", "options", "head", "trace"}


def main() -> None:
    configs = json.load(sys.stdin)

    from stapel_billing._codegen import _configure

    _configure()

    from django.test import override_settings
    from django.urls import clear_url_caches
    from drf_spectacular.generators import SchemaGenerator

    from stapel_billing import codegen_urls, urls, urls_v1
    from stapel_billing.conf import billing_settings

    out = []
    for config in configs:
        with override_settings(STAPEL_BILLING=config):
            billing_settings.reload()
            importlib.reload(urls_v1)
            importlib.reload(urls)
            importlib.reload(codegen_urls)
            clear_url_caches()
            schema = SchemaGenerator(patterns=codegen_urls.urlpatterns).get_schema(
                request=None, public=True
            )
        out.append(sorted(
            [p, m] for p, item in schema["paths"].items() for m in item if m in _METHODS
        ))
    json.dump(out, sys.stdout)


if __name__ == "__main__":
    main()
