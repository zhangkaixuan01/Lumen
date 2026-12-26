"""Behavior shared by the old entry points and their non-HTTP callers."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.agents.ops import connection_validator, edge_edits, edge_rules, serializers
from app.api.v1 import teams
from app.models import Base
from app.models.team import Team, TeamMember
from app.models.user import User
from app.services import library_ops, team_access, video_breakdown


def test_slot_aliases_and_errors():
    slots = ("first_frame", "last_frame", "reference", "audio_drive", "video_ref")
    aliases = {
        "start_frame": "first_frame",
        "end_frame": "last_frame",
        "ref": "reference",
        "reference_image": "reference",
        "audio": "audio_drive",
        "ref_audio": "audio_drive",
        "reference_audio": "audio_drive",
        "video": "video_ref",
        "ref_video": "video_ref",
        "reference_video": "video_ref",
    }
    assert serializers.VALID_EDGE_SLOTS == slots
    assert serializers.EDGE_SLOT_SYNONYMS == aliases
    for raw in (None, "", "  ", " NoNe "):
        assert serializers.normalize_edge_slot(raw) == (None, None)
    for raw in (*slots, *aliases):
        value = f"  {raw.upper()} "
        expected = aliases.get(raw, raw)
        assert serializers.normalize_edge_slot(value) == (expected, None)
        assert connection_validator._edge_slot(SimpleNamespace(edge_meta={"slot": value})) == expected
    assert edge_edits.normalize_edge_slot(" Bad ") == (
        None,
        "不支持的连线槽位 ' Bad '，可选值为: first_frame, last_frame, reference, audio_drive, video_ref",
    )
    assert serializers._is_derived_provenance_edge(SimpleNamespace(edge_meta={"relation": " Derived "}))
    for meta in [None, "derived", {}, {"relation": "input"}]:
        assert not serializers._is_derived_provenance_edge(SimpleNamespace(edge_meta=meta))


async def test_team_queries_preserve_caller_input_semantics_and_transaction():
    db = AsyncMock(spec=AsyncSession)
    assert await teams.get_user_accessible_team_ids(None, "u") == set()
    assert await teams.get_user_accessible_team_ids(db, None) == set()
    assert await library_ops.get_user_team_ids(db, "  ") == set()
    db.scalars.assert_not_called()

    engine = create_async_engine("sqlite+aiosqlite://")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with AsyncSession(engine) as session:
            session.add_all(User(id=uid, username=uid, nickname=uid, password_hash="x") for uid in ("u", "v", "w"))
            await session.flush()
            session.add_all(
                Team(id=tid, name=tid, owner_id=owner)
                for tid, owner in [("owned", "u"), ("both", "u"), ("joined", "v"), ("private", "v")]
            )
            await session.flush()
            session.add_all(TeamMember(team_id=tid, user_id="u") for tid in ("joined", "both"))
            await session.flush()
            expected = {"owned", "joined", "both"}
            for query in (teams.get_user_accessible_team_ids, video_breakdown.get_user_accessible_team_ids):
                assert await query(session, "u") == expected
                assert await query(session, " u ") == set()
                assert await query(session, "w") == set()
            assert await library_ops.get_user_team_ids(session, " u ") == expected
            await session.rollback()
            assert await teams.get_user_accessible_team_ids(session, "u") == set()
    finally:
        await engine.dispose()


def test_entry_points_forward_to_the_same_implementations():
    assert serializers.normalize_edge_slot is edge_rules.normalize_edge_slot
    assert serializers._is_derived_provenance_edge is edge_rules._is_derived_provenance_edge
    assert serializers.EDGE_SLOT_SYNONYMS is edge_rules.EDGE_SLOT_SYNONYMS
    assert serializers.VALID_EDGE_SLOTS is edge_rules.VALID_EDGE_SLOTS
    assert teams.get_user_accessible_team_ids is team_access.get_user_accessible_team_ids
    assert video_breakdown.get_user_accessible_team_ids is team_access.get_user_accessible_team_ids


def test_model_entry_points_keep_original_bindings_and_legacy_flags():
    from app.agents import model_policy, model_selection
    from app.agents.ops import event_snapshots
    from app.core import model_catalog, model_params

    assert serializers.NODE_MODEL_CATALOG is model_catalog.NODE_MODEL_CATALOG
    assert serializers.normalize_node_model_spec is model_catalog.normalize_node_model_spec
    assert serializers.enforce_economy_tier_model_guard is model_policy.enforce_economy_tier_model_guard
    assert serializers.resolve_smart_default_node_model is model_selection.resolve_smart_default_node_model
    assert serializers.serialize_node_for_sse is event_snapshots.serialize_node_for_sse
    assert serializers._coerce_param_bool is model_params.is_enabled_param
    for flag in [False, 0, "", "0", "false", " NO ", "off", "none"]:
        assert not model_params.is_enabled_param(flag)
        assert not model_params.parse_provider_flag(flag, default=True)
    for flag in [True, 1, "1", " ON ", "true", "yes"]:
        assert model_params.is_enabled_param(flag)
        assert model_params.parse_provider_flag(flag)
    # Absent provider flags inherit their default. Non-empty historical
    # strings still pass the provider check but must not enable quote options.
    assert model_params.parse_provider_flag(None, default=True)
    assert not model_params.is_enabled_param(None)
    assert model_params.parse_provider_flag("legacy")
    assert not model_params.is_enabled_param("legacy")
