"""Anonymous app subscriptions. The device token stays in the request body."""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError

from app.api.deps import DbDep
from app.core.rate_limit import limit_anonymous
from app.models.tables import DeviceSubscription, Group, GroupType


class PrivateRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request: Request):
            try:
                return await handler(request)
            except SQLAlchemyError:
                # SQL exception strings can contain the bound device token.
                raise HTTPException(503, "기기 구독 저장소를 사용할 수 없습니다.") from None
            except RequestValidationError:
                # FastAPI's default 422 includes raw input, even for unexpected fields.
                raise HTTPException(422, "기기 구독 요청 형식을 확인하세요.") from None

        return handle


def limit(request: Request) -> None:
    limit_anonymous(request, "device-subscriptions")


router = APIRouter(
    prefix="/device-subscriptions",
    tags=["push"],
    route_class=PrivateRoute,
    dependencies=[Depends(limit)],
    responses={
        429: {"description": "요청 한도 초과"},
        422: {"description": "구독 형식 또는 학급 오류"},
        503: {"description": "점검 중 또는 저장소 오류"},
    },
)


class Device(BaseModel):
    model_config = ConfigDict(extra="forbid")
    push_token: str = Field(
        min_length=32,
        max_length=2048,
        pattern=r"^[A-Za-z0-9_:=.\-]+$",
        json_schema_extra={"writeOnly": True},
    )


class Subscription(Device):
    platform: Literal["ios", "android"]
    group_ids: list[Annotated[int, Field(strict=True, gt=0, le=2147483647)]] = Field(
        min_length=1, max_length=100
    )


@router.put("", status_code=204)
def subscribe(body: Subscription, db: DbDep) -> None:
    """토큰별 학급 목록을 교체한다. 같은 요청을 반복해도 한 건만 유지한다."""
    ids = sorted(set(body.group_ids))
    classes = db.scalars(
        select(Group.id)
        .where(Group.id.in_(ids), Group.type == GroupType.class_)
        .with_for_update(read=True)
    ).all()
    if len(classes) != len(ids):
        raise HTTPException(422, "등록된 학급만 구독할 수 있습니다.")
    stmt = insert(DeviceSubscription).values(
        push_token=body.push_token, platform=body.platform, group_ids=ids
    )
    db.execute(
        stmt.on_conflict_do_update(
            index_elements=[DeviceSubscription.push_token],
            set_={"platform": stmt.excluded.platform, "group_ids": stmt.excluded.group_ids},
            where=or_(
                DeviceSubscription.platform != stmt.excluded.platform,
                DeviceSubscription.group_ids != stmt.excluded.group_ids,
            ),
        )
    )
    db.commit()


@router.delete("", status_code=204)
def unsubscribe(body: Device, db: DbDep) -> None:
    """구독 유무를 노출하지 않고 해당 기기의 구독을 해지한다."""
    db.execute(delete(DeviceSubscription).where(DeviceSubscription.push_token == body.push_token))
    db.commit()
