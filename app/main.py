"""FastAPI application for the costume-panel re-labelling (补签) service."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from . import services
from .db import create_db_engine, create_session_factory, get_db, init_db
from .schemas import (
    BatchCreate,
    BatchDetail,
    BatchSummary,
    IssueResult,
    PiecePatch,
    RemeasureResult,
    RevealRequest,
    RevealResult,
)

TAGS = [
    {
        "name": "补签",
        "description": (
            "录入至多 40 个带临时号的裁片和等量纸样片位（两处缝边长度，整毫米），"
            "全批共用容差。发签只给在每种整批配法中都对应同一片位的裁片；"
            "整批配不齐时停发。"
        ),
    },
    {
        "name": "复测",
        "description": "更正裁片尺寸后重算整批；已发签的归属若无法再唯一证实，转为待揭。",
    },
    {
        "name": "揭签",
        "description": "确认揭掉待揭签，释放其占用的裁片和片位。",
    },
]


@asynccontextmanager
async def lifespan(app: FastAPI):
    engine = create_db_engine()
    init_db(engine)
    app.state.engine = engine
    app.state.SessionLocal = create_session_factory(engine)
    yield
    engine.dispose()


app = FastAPI(
    title="戏服裁片补签 API",
    version="1.0.0",
    description=(
        "服装组找回可拆裁片的纸样编号。\n\n"
        "**判定规则**\n"
        "- 两处缝边长度差都在全批共用容差（含边界）内，才可配对。\n"
        "- 整批必须一片一位（完全匹配）；任一裁片或片位落空即停发。\n"
        "- 只给在**每一种**整批配法中都对应同一片位的裁片发签。\n"
        "- 复测可更正裁片尺寸；已发签的归属若无法再唯一证实，列为待揭。\n"
        "- 待揭签仍占用裁片和片位，确认揭掉才释放。\n\n"
        "**交错办理约定（本次修复）**\n"
        "- 一次 `/issue` 的判断与回包来自同一次办理：`pending` 是本次的待揭列表，"
        "`blocked` 逐条列出挡住补发的强制配对及其待揭签。\n"
        "- 揭签前办理：被待揭签占用的配对不发新签，挡住它的签就在 `pending`/`blocked` 中列出。\n"
        "- 揭签后办理：归属仍能唯一证实、裁片和片位都已空着的配对，当次 `/issue` 立即补发。\n"
        "- 同一张旧签只允许一笔 `reveal` 成功并报告释放；其余确认返回 409“该签已揭掉”。\n"
        "- 已补发的新签继续按部分唯一索引占用裁片和片位。\n\n"
        "**演示顺序**：`POST /demo/batches` 生成标准示例批次；"
        "`POST /demo/interleaving` 生成揭签/补发交错（交叉占用）批次；"
        "随后 `POST /batches/{id}/issue` → `POST /tags/{tag_id}/reveal` → "
        "再 `POST /batches/{id}/issue` → `GET /batches/{id}` 查签。"
    ),
    openapi_tags=TAGS,
    lifespan=lifespan,
)


@app.exception_handler(services.ServiceError)
async def _service_error_handler(request: Request, exc: services.ServiceError):
    from fastapi.responses import JSONResponse

    return JSONResponse(status_code=exc.status_code, content={"detail": exc.message})


@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse(url="/docs")


@app.get("/health", tags=["运维"], summary="健康检查")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post(
    "/demo/batches",
    response_model=BatchDetail,
    tags=["补签"],
    status_code=201,
    summary="生成演示批次（补签示例）",
)
def create_demo_batch(db: Annotated[Session, Depends(get_db)]) -> BatchDetail:
    """Create a small batch that exercises the whole workflow.

    Four pieces and four slots with a shared tolerance of 1 mm:

    * ``T-01``/``P-A``, ``T-03``/``P-C`` and ``T-04``/``P-D`` are unique fits.
    * ``T-02`` (100,102) only fits ``P-B`` (100,101), while ``T-01`` (100,100)
      also fits ``P-B``.  There is still exactly one full matching, so
      recording the batch (``POST /demo/batches``) already issues all four
      tags; ``POST /batches/{id}/issue`` returns the same set as already
      issued.

    Re-measuring ``T-02`` to ``(100,101)`` (use ``PATCH /batches/{id}/pieces/
    {piece_id}`` with ``length_b: 101``) makes ``T-01`` and ``T-02``
    interchangeable between ``P-A`` and ``P-B``.  The batch still matches,
    but those two tags can no longer be uniquely proven, so they become
    待揭 while ``T-03``/``T-04`` stay issued.  Revealing one 待揭 tag releases
    its piece and slot; re-measuring ``T-02`` back to 102 then lets the issue
    endpoint re-tag the released piece.
    """
    payload = BatchCreate.model_validate(
        {
            "tolerance_mm": 1,
            "pieces": [
                {"temp_no": "T-01", "length_a": 100, "length_b": 100},
                {"temp_no": "T-02", "length_a": 100, "length_b": 102},
                {"temp_no": "T-03", "length_a": 300, "length_b": 300},
                {"temp_no": "T-04", "length_a": 500, "length_b": 500},
            ],
            "slots": [
                {"slot_no": "P-A", "length_a": 100, "length_b": 100},
                {"slot_no": "P-B", "length_a": 100, "length_b": 101},
                {"slot_no": "P-C", "length_a": 300, "length_b": 300},
                {"slot_no": "P-D", "length_a": 500, "length_b": 500},
            ],
        }
    )
    return services.create_batch(db, payload)


@app.post(
    "/demo/interleaving",
    response_model=BatchDetail,
    tags=["补签"],
    status_code=201,
    summary="生成揭签/补发交错演示批次（两张待揭签交叉占用）",
)
def create_interleaving_demo(db: Annotated[Session, Depends(get_db)]) -> BatchDetail:
    """Build the crossed-blocker state used to demonstrate the fixed handling.

    Two exact pairs are recorded and issued first: ``X0``(100,100)->``Q0``
    and ``X1``(200,200)->``Q1``.  Re-measuring swaps the evidence so the
    unique full matching becomes ``X0``->``Q1`` and ``X1``->``Q0``; the two
    old tags are demoted to ``pending`` and keep occupying their original
    piece/slot (crossed).

    Walkthrough from ``/docs``:

    1. ``POST /batches/{id}/issue`` before any reveal -> ``newly_issued`` is
       empty and ``blocked`` lists both forced pairs with the exact pending
       tags that block them; those tags are also in ``pending``.
    2. ``POST /tags/{old_tag_id}/reveal`` for one (or both) old tag(s),
       ``{"confirm": true}``; a second concurrent/duplicate confirmation of
       the same tag returns 409 with the already-revealed message.
    3. ``POST /batches/{id}/issue`` again -> every still-free, uniquely proven
       pair is replenished in that same call; remaining blockers stay listed.
    4. ``GET /batches/{id}`` (查签) shows revealed old tags plus the new
       ``issued`` tags occupying the released pieces/slots.
    """
    payload = BatchCreate.model_validate(
        {
            "tolerance_mm": 0,
            "pieces": [
                {"temp_no": "X0", "length_a": 100, "length_b": 100},
                {"temp_no": "X1", "length_a": 200, "length_b": 200},
            ],
            "slots": [
                {"slot_no": "Q0", "length_a": 100, "length_b": 100},
                {"slot_no": "Q1", "length_a": 200, "length_b": 200},
            ],
        }
    )
    detail = services.create_batch(db, payload)
    bid = detail.batch.id
    piece_id_by_no = {p.temp_no: p.id for p in detail.pieces}
    # Swap the booked evidence: the old batch is momentarily unmatchable, so
    # both issued tags are demoted to pending; the second correction leaves a
    # unique crossed matching while the old tags still reserve their sides.
    services.remeasure_piece(
        db, bid, piece_id_by_no["X0"], PiecePatch(length_a=200, length_b=200)
    )
    services.remeasure_piece(
        db, bid, piece_id_by_no["X1"], PiecePatch(length_a=100, length_b=100)
    )
    return services.batch_detail(db, services.get_batch(db, bid))


@app.post(
    "/batches",
    response_model=BatchDetail,
    status_code=201,
    tags=["补签"],
    summary="录入裁片与片位（至多 40 对，两处缝边长度，整毫米，全批共用容差）",
)
def create_batch(payload: BatchCreate, db: Annotated[Session, Depends(get_db)]) -> BatchDetail:
    return services.create_batch(db, payload)


@app.get("/batches", response_model=list[BatchSummary], tags=["补签"], summary="列出批次")
def list_batches(db: Annotated[Session, Depends(get_db)]) -> list[BatchSummary]:
    return services.list_batches(db)


@app.get("/batches/{batch_id}", response_model=BatchDetail, tags=["补签"], summary="批次详情")
def get_batch(batch_id: int, db: Annotated[Session, Depends(get_db)]) -> BatchDetail:
    return services.batch_detail(db, services.get_batch(db, batch_id))


@app.get(
    "/batches/{batch_id}/analysis",
    tags=["补签"],
    summary="整批配法分析（强制配对 / 存疑裁片）",
)
def get_analysis(batch_id: int, db: Annotated[Session, Depends(get_db)]) -> dict:
    """Return every forced pairing and every piece that is still ambiguous."""
    return services.analysis_view(services.get_batch(db, batch_id))


@app.post(
    "/batches/{batch_id}/issue",
    response_model=IssueResult,
    tags=["补签"],
    summary="按入账尺寸发签（可重复调用补签）",
)
def issue_batch(batch_id: int, db: Annotated[Session, Depends(get_db)]) -> IssueResult:
    return services.issue_batch(db, batch_id)


@app.patch(
    "/batches/{batch_id}/pieces/{piece_id}",
    response_model=RemeasureResult,
    tags=["复测"],
    summary="复测：更正裁片尺寸并重算整批",
)
def remeasure(
    batch_id: int,
    piece_id: int,
    payload: PiecePatch,
    db: Annotated[Session, Depends(get_db)],
) -> RemeasureResult:
    return services.remeasure_piece(db, batch_id, piece_id, payload)


@app.post(
    "/tags/{tag_id}/reveal",
    response_model=RevealResult,
    tags=["揭签"],
    summary="确认揭掉待揭签并释放裁片与片位",
)
def reveal(
    tag_id: int, payload: RevealRequest, db: Annotated[Session, Depends(get_db)]
) -> RevealResult:
    return services.reveal_tag(db, tag_id, payload.confirm)
