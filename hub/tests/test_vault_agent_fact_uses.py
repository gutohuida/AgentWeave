"""An agent asks which requirements cite one fact (`agents-can-search-and-navigate-the-vault`
FR-6, criterion fact-uses-one-fact)."""

import pytest

from ._spec_confirmations import confirm_criteria
from .test_spec_documents_api import PATH, _create, _submit, run_headers  # noqa: F401
from .test_vault_readers import AGENT_ACTIONS, _run_headers
from .test_vault_spec_check import (
    JANUARY,
    _fact,
    _payload,
    _requirement,
    _source,
)


@pytest.mark.asyncio
async def test_fact_uses_one_fact(app, auth_headers, run_headers, tmp_path) -> None:  # noqa: F811
    january = await _source(app, auth_headers, JANUARY, "2026-01-10")
    x = await _fact(app, auth_headers, tmp_path, january, "Refunds up to 300 need none.")
    y = await _fact(app, auth_headers, tmp_path, january, "Refunds are paid in euros.")
    await _create(app, auth_headers)
    saved = await _submit(
        app, run_headers, _payload(_requirement("r1", "Refunds are logged.", [x])), path=PATH
    )
    assert saved.status_code == 200, saved.text
    await confirm_criteria(PATH)

    headers = await _run_headers("run-uses", "alpha")

    async def ask(fact: str):
        return await app.get(f"{AGENT_ACTIONS}/vault/facts/{fact}/uses", headers=headers)

    cited = await ask(x)
    assert cited.status_code == 200, cited.text
    uses = cited.json()["requirements"]
    assert len(uses) == 1
    assert uses[0]["document"] == PATH
    assert uses[0]["identifier"].startswith("FR-")
    assert uses[0]["statement"] == "Refunds are logged."

    uncited = await ask(y)
    assert uncited.status_code == 200 and uncited.json()["requirements"] == []

    assert (await ask("fct-nope")).status_code == 404
    assert (await ask(january)).status_code == 404  # a source is not a fact
