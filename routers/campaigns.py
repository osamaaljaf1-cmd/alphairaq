"""Campaigns (permission page "campaigns"): a manager launches item / collection / quota campaigns
with a goal per rep and follows the ranking; a rep sees the running campaigns of his league, his own
bar, the top three, his team and his badges. Scoring: services/campaigns.py.

Manage = the admin, or a role with edit on the page; a manager acts on his team only."""
import json
from datetime import date, datetime, timedelta, timezone
from typing import Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import get_db
from dependencies.auth import get_current_user
from models.campaigns import (
    CAMPAIGN_LEAGUES, KINDS, LEAGUES, Campaign_goals, Campaign_order_picks, Campaign_package_lines, Campaign_products,
    Campaign_rejections, Campaign_results, Campaigns, Rep_leagues, Team_members, Teams,
)
from models.orders import Orders
from models.products import Products
from models.representatives import Representatives
from routers.coaching import _team_ids
from schemas.auth import UserResponse
from services.access import require_view_any
from services.coaching_brief import COUNTED_ORDER_STATUSES
from services.campaigns import (
    TOP, badges, campaign_reps, game_reps, leagues_of, standings, suggest_goals, teams_of, today_b,
)
from services.permission_check import has_permission, resolve_user_role

router = APIRouter(prefix="/api/v1/campaigns", tags=["campaigns"])

PAGE = "campaigns"


async def _role(db: AsyncSession, user: UserResponse) -> Optional[str]:
    return await require_view_any(db, user, (PAGE,))


async def _manager(db: AsyncSession, user: UserResponse) -> Optional[List[int]]:
    """403 unless the caller manages campaigns; returns his team (None = every rep)."""
    role = await _role(db, user)
    if role not in (None, "admin") and not await has_permission(db, role, PAGE, "edit"):
        raise HTTPException(status_code=403, detail="إدارة الحملات للمدير")
    return await _team_ids(db, user)


async def _me(db: AsyncSession, user: UserResponse) -> Optional[Representatives]:
    return (await db.execute(select(Representatives).where(Representatives.user_id == user.id))).scalars().first()


def _in_team(team: Optional[List[int]], rep_id: int) -> None:
    if team is not None and rep_id not in team:
        raise HTTPException(status_code=403, detail="هذا المندوب ليس من فريقك")


async def _campaign(db: AsyncSession, campaign_id: int) -> Campaigns:
    c = await db.get(Campaigns, campaign_id)
    if c is None:
        raise HTTPException(status_code=404, detail="الحملة غير موجودة")
    return c


def _state(c: Campaigns, today: date) -> str:
    if c.status == "final":
        return "final"
    if today < date.fromisoformat(c.start_date):
        return "upcoming"
    if today > date.fromisoformat(c.end_date):
        return "ended"
    return "running"


async def _campaign_out(db: AsyncSession, c: Campaigns) -> dict:
    products = (await db.execute(select(Campaign_products.product_id, Products.name).join(
        Products, Products.id == Campaign_products.product_id).where(Campaign_products.campaign_id == c.id))).all()
    lines = (await db.execute(select(Campaign_package_lines, Products.name).join(
        Products, Products.id == Campaign_package_lines.product_id).where(Campaign_package_lines.campaign_id == c.id))).all()
    return {
        "id": c.id, "name": c.name, "kind": c.kind, "league": c.league, "start_date": c.start_date, "end_date": c.end_date,
        "prize": c.prize, "prize_value": c.prize_value, "bonus_pct": c.bonus_pct, "min_collection_pct": c.min_collection_pct, "status": c.status, "state": _state(c, today_b()),
        "products": [{"product_id": p, "name": n} for p, n in products],
        # bonus_pct here is the one in force (the line's own, else the campaign's); own_bonus_pct is what the line set
        "package": [{"product_id": l.product_id, "name": n, "min_qty": l.min_qty, "essential": bool(l.min_qty),
                     "gift_value": l.gift_value or 0, "own_bonus_pct": l.bonus_pct,
                     "bonus_pct": l.bonus_pct if l.bonus_pct is not None else c.bonus_pct}
                    for l, n in sorted(lines, key=lambda x: (not x[0].min_qty, x[1] or ""))],
    }


# ---------------------------------------------------------------- setup: leagues, teams

@router.get("/setup")
async def setup(db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    team = await _manager(db, current_user)
    reps = await game_reps(db, team)
    lg = await leagues_of(db, [r.id for r in reps])
    names, members = await teams_of(db)
    products = (await db.execute(select(Products.id, Products.name).order_by(Products.name))).all()
    return {
        "reps": [{"representative_id": r.id, "name": r.name, "league": lg[r.id], "team_id": members.get(r.id)} for r in reps],
        "teams": [{"id": t, "name": n} for t, n in sorted(names.items(), key=lambda x: x[1] or "")],
        "products": [{"id": p, "name": n} for p, n in products],
    }


class LeagueIn(BaseModel):
    league: str


@router.put("/leagues/{rep_id}")
async def set_league(rep_id: int, data: LeagueIn, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    team = await _manager(db, current_user)
    _in_team(team, rep_id)
    if data.league not in LEAGUES:
        raise HTTPException(status_code=422, detail="الدوري بغداد أو محافظات")
    row = await db.get(Rep_leagues, rep_id)
    if row is None:
        db.add(Rep_leagues(representative_id=rep_id, league=data.league))
    else:
        row.league = data.league
    await db.commit()
    return {"ok": True}


class TeamIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)
    member_ids: Optional[List[int]] = None


async def _set_members(db: AsyncSession, team_id: int, member_ids: List[int], team: Optional[List[int]]) -> None:
    for rid in member_ids:
        _in_team(team, rid)
    mine = [rid for rid in (await db.execute(select(Team_members.representative_id).where(Team_members.team_id == team_id))).scalars().all()]
    # a manager only moves his own reps: the others in this team stay
    keep = [rid for rid in mine if team is not None and rid not in team]
    await db.execute(delete(Team_members).where(Team_members.team_id == team_id))
    await db.execute(delete(Team_members).where(Team_members.representative_id.in_(member_ids or [-1])))  # one team per rep
    for rid in dict.fromkeys(keep + member_ids):
        db.add(Team_members(team_id=team_id, representative_id=rid))


@router.post("/teams")
async def create_team(data: TeamIn, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    team = await _manager(db, current_user)
    t = Teams(name=data.name.strip())
    db.add(t)
    await db.flush()
    await _set_members(db, t.id, data.member_ids or [], team)
    await db.commit()
    return {"id": t.id, "name": t.name}


@router.put("/teams/{team_id}")
async def update_team(team_id: int, data: TeamIn, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    team = await _manager(db, current_user)
    t = await db.get(Teams, team_id)
    if t is None:
        raise HTTPException(status_code=404, detail="الفريق غير موجود")
    t.name = data.name.strip()
    if data.member_ids is not None:
        await _set_members(db, team_id, data.member_ids, team)
    await db.commit()
    return {"id": t.id, "name": t.name}


@router.delete("/teams/{team_id}")
async def delete_team(team_id: int, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    await _manager(db, current_user)
    await db.execute(delete(Team_members).where(Team_members.team_id == team_id))
    await db.execute(delete(Teams).where(Teams.id == team_id))
    await db.commit()
    return {"ok": True}


# ---------------------------------------------------------------- campaigns

class PackageLine(BaseModel):
    product_id: int
    min_qty: Optional[int] = Field(None, ge=0)  # set (> 0) = essential
    bonus_pct: Optional[float] = Field(None, ge=0, le=100)  # None = the campaign's
    gift_value: float = Field(0, ge=0)  # IQD per piece sold


class CampaignIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    kind: str
    league: str = "all"
    start_date: str
    end_date: str
    prize: Optional[str] = Field(None, max_length=300)
    prize_value: Optional[float] = Field(None, gt=0)
    bonus_pct: Optional[float] = Field(None, ge=0, le=100)
    min_collection_pct: Optional[float] = Field(80, ge=0, le=100)
    product_ids: List[int] = []
    package: List[PackageLine] = []
    goals: Dict[int, float] = {}


def _validate(data: CampaignIn) -> None:
    if data.kind not in KINDS:
        raise HTTPException(status_code=422, detail="نوع الحملة غير معروف")
    if data.league not in CAMPAIGN_LEAGUES:
        raise HTTPException(status_code=422, detail="الدوري غير معروف")
    try:
        s, e = date.fromisoformat(data.start_date), date.fromisoformat(data.end_date)
    except ValueError:
        raise HTTPException(status_code=422, detail="تاريخ غير صحيح")
    if e < s:
        raise HTTPException(status_code=422, detail="تاريخ النهاية قبل البداية")
    if data.kind == "item" and not data.product_ids:
        raise HTTPException(status_code=422, detail="اختر مادة واحدة على الأقل")
    if data.kind == "quota":
        if not data.prize_value:
            raise HTTPException(status_code=422, detail="حدد قيمة الجائزة (مجموع الهدية الي يكمّل الكوتا)")
        if not any(l.min_qty for l in data.package):
            raise HTTPException(status_code=422, detail="الكوتا تحتاج مادة أساسية وحدة على الأقل بأقل كمية")
        if not any(l.gift_value for l in data.package):
            raise HTTPException(status_code=422, detail="حدد قيمة الهدية بالقطعة لمادة وحدة على الأقل")
    if any(g is not None and g <= 0 for g in data.goals.values()):
        raise HTTPException(status_code=422, detail="الهدف لازم أكبر من صفر")


async def _write(db: AsyncSession, c: Campaigns, data: CampaignIn, team: Optional[List[int]]) -> None:
    c.name, c.kind, c.league = data.name.strip(), data.kind, data.league
    c.start_date, c.end_date, c.prize = data.start_date, data.end_date, (data.prize or "").strip() or None
    c.min_collection_pct = data.min_collection_pct if data.kind in ("item", "quota") else None
    c.prize_value = data.prize_value if data.kind == "quota" else None
    c.bonus_pct = data.bonus_pct if data.kind == "quota" else None
    await db.flush()
    await db.execute(delete(Campaign_products).where(Campaign_products.campaign_id == c.id))
    await db.execute(delete(Campaign_package_lines).where(Campaign_package_lines.campaign_id == c.id))
    if data.kind == "item":
        for pid in dict.fromkeys(data.product_ids):
            db.add(Campaign_products(campaign_id=c.id, product_id=pid))
    if data.kind == "quota":
        for l in {l.product_id: l for l in data.package}.values():
            db.add(Campaign_package_lines(campaign_id=c.id, product_id=l.product_id, min_qty=l.min_qty or None,
                                          bonus_pct=l.bonus_pct, gift_value=l.gift_value))
    await _write_goals(db, c, data.goals, team)


async def _write_goals(db: AsyncSession, c: Campaigns, goals: Dict[int, Optional[float]], team: Optional[List[int]]) -> None:
    for rid, goal in goals.items():
        _in_team(team, int(rid))
        await db.execute(delete(Campaign_goals).where(Campaign_goals.campaign_id == c.id, Campaign_goals.representative_id == int(rid)))
        if goal is not None:
            db.add(Campaign_goals(campaign_id=c.id, representative_id=int(rid), goal=float(goal)))


@router.post("")
async def create_campaign(data: CampaignIn, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    team = await _manager(db, current_user)
    _validate(data)
    c = Campaigns(name=data.name, kind=data.kind, league=data.league, start_date=data.start_date, end_date=data.end_date,
                  status="active", created_by=current_user.id)
    db.add(c)
    await _write(db, c, data, team)
    await db.commit()
    return await _campaign_out(db, c)


@router.put("/{campaign_id}")
async def update_campaign(campaign_id: int, data: CampaignIn, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    team = await _manager(db, current_user)
    c = await _campaign(db, campaign_id)
    if c.status == "final":
        raise HTTPException(status_code=409, detail="النتائج معتمدة — الحملة مقفلة")
    _validate(data)
    await _write(db, c, data, team)
    await db.commit()
    return await _campaign_out(db, c)


class GoalsIn(BaseModel):
    goals: Dict[int, Optional[float]]


@router.put("/{campaign_id}/goals")
async def set_goals(campaign_id: int, data: GoalsIn, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    team = await _manager(db, current_user)
    c = await _campaign(db, campaign_id)
    if c.status == "final":
        raise HTTPException(status_code=409, detail="النتائج معتمدة — الحملة مقفلة")
    if any(g is not None and g <= 0 for g in data.goals.values()):
        raise HTTPException(status_code=422, detail="الهدف لازم أكبر من صفر")
    await _write_goals(db, c, data.goals, team)
    await db.commit()
    return {"ok": True}


@router.get("/{campaign_id}/suggest")
async def suggest(campaign_id: int, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    team = await _manager(db, current_user)
    c = await _campaign(db, campaign_id)
    return {str(k): v for k, v in (await suggest_goals(db, c, await campaign_reps(db, c, team))).items()}


@router.delete("/{campaign_id}")
async def delete_campaign(campaign_id: int, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    await _manager(db, current_user)
    c = await _campaign(db, campaign_id)
    if c.status == "final":
        raise HTTPException(status_code=409, detail="النتائج معتمدة — ما تنحذف")
    for model in (Campaign_products, Campaign_package_lines, Campaign_goals, Campaign_rejections, Campaign_order_picks):
        await db.execute(delete(model).where(model.campaign_id == c.id))
    await db.delete(c)
    await db.commit()
    return {"ok": True}


# ---------------------------------------------------------------- reading

async def _visible(db: AsyncSession, user: UserResponse) -> tuple:
    """(role, manager team or None, the caller's rep row or None, can manage)"""
    role = await _role(db, user)
    manage = role in (None, "admin") or await has_permission(db, role, PAGE, "edit")
    me = await _me(db, user)
    return role, (await _team_ids(db, user)) if manage else None, me, manage


def _public(row: dict) -> dict:
    return {k: row[k] for k in ("representative_id", "name", "pct", "rank")}


async def _detail(db: AsyncSession, c: Campaigns, user: UserResponse) -> dict:
    role, team, me, manage = await _visible(db, user)
    out = await _campaign_out(db, c)
    if c.status == "final":
        frozen = (await db.execute(select(Campaign_results.payload).where(Campaign_results.campaign_id == c.id))).scalar()
        st = json.loads(frozen) if frozen else {"rows": [], "leagues": {}, "teams": [], "awards": {}}
    else:
        st = await standings(db, c, await campaign_reps(db, c))
    if manage:
        rows = [r for r in st["rows"] if team is None or r["representative_id"] in team]
        leagues = {lg: [r for r in rs if team is None or r["representative_id"] in team] for lg, rs in st["leagues"].items()}
        awards = dict(st["awards"], new_pharmacies=[a for a in st["awards"].get("new_pharmacies", [])
                                                    if team is None or a["representative_id"] in team])
        return dict(out, manage=True, rows=rows, leagues=leagues, teams=st["teams"], awards=awards)
    if me is None:
        raise HTTPException(status_code=403, detail="الحملات للمندوبين والمدراء")
    mine = next((r for r in st["rows"] if r["representative_id"] == me.id), None)
    league = mine["league"] if mine else (await leagues_of(db, [me.id]))[me.id]
    top = [_public(r) for r in st["leagues"].get(league, []) if r.get("rank") and r["rank"] <= TOP]
    my_new = next((a["count"] for a in st["awards"].get("new_pharmacies", []) if a["representative_id"] == me.id), 0)
    return dict(out, manage=False, me=mine, top=top, teams=st["teams"],
                awards={"improvement": st["awards"].get("improvement"), "my_new_pharmacies": my_new})


@router.get("")
async def list_campaigns(db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    role, team, me, manage = await _visible(db, current_user)
    rows = (await db.execute(select(Campaigns).order_by(Campaigns.start_date.desc(), Campaigns.id.desc()))).scalars().all()
    today = today_b()
    out = []
    my_league = (await leagues_of(db, [me.id]))[me.id] if me and not manage else None
    for c in rows:
        if not manage:
            if me is None or (c.league != "all" and c.league != my_league):
                continue
            if _state(c, today) == "upcoming" or date.fromisoformat(c.end_date) < today - timedelta(days=30):
                continue
        item = await _campaign_out(db, c)
        if not manage and _state(c, today) == "running":
            st = await standings(db, c, await campaign_reps(db, c))
            mine = next((r for r in st["rows"] if r["representative_id"] == me.id), None)
            item["me"] = mine
        out.append(item)
    return {"manage": manage, "items": out}


# static paths before "/{campaign_id}"
@router.get("/notifications")
async def notifications(db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    me = await _me(db, current_user)
    if me is None or me.role not in ("rep", "sales"):
        return []
    try:
        await _role(db, current_user)
    except HTTPException:
        return []  # the page is not open to this role yet
    league = (await leagues_of(db, [me.id]))[me.id]
    today = today_b()
    out = []
    for c in (await db.execute(select(Campaigns))).scalars().all():
        if c.league not in ("all", league):
            continue
        s, e = date.fromisoformat(c.start_date), date.fromisoformat(c.end_date)
        if c.status == "final" and c.finalized_at and (datetime.now(timezone.utc) - c.finalized_at.replace(tzinfo=c.finalized_at.tzinfo or timezone.utc)).days <= 3:
            out.append({"kind": "campaign_final", "campaign_id": c.id, "text": f"انعلنت نتائج حملة {c.name}"})
        elif c.status != "final" and s <= today <= s + timedelta(days=1):
            out.append({"kind": "campaign_started", "campaign_id": c.id, "text": f"انطلقت حملة {c.name} — تخلص {c.end_date}"})
        elif c.status != "final" and e == today + timedelta(days=1):
            out.append({"kind": "campaign_ending", "campaign_id": c.id, "text": f"حملة {c.name} تخلص باچر"})
    return out


@router.get("/badges")
async def get_badges(month: Optional[str] = Query(None), rep_id: Optional[int] = Query(None), db: AsyncSession = Depends(get_db),
                     current_user: UserResponse = Depends(get_current_user)):
    role, team, me, manage = await _visible(db, current_user)
    if rep_id is None or (me is not None and rep_id == me.id):
        if me is None:
            raise HTTPException(status_code=422, detail="اختر المندوب")
        rep = me
    else:
        if not manage:
            raise HTTPException(status_code=403, detail="هذه الشارات ليست لك")
        _in_team(team, rep_id)
        rep = await db.get(Representatives, rep_id)
        if rep is None:
            raise HTTPException(status_code=404, detail="المندوب غير موجود")
    return await badges(db, rep, month or today_b().isoformat()[:7])


@router.get("/packages")
async def packages(db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """The packages of the running quota campaigns (the order screen fills the lines from them)."""
    me = await _me(db, current_user)
    league = (await leagues_of(db, [me.id]))[me.id] if me else None
    today = today_b().isoformat()
    out = []
    for c in (await db.execute(select(Campaigns).where(Campaigns.kind == "quota", Campaigns.status == "active",
                                                       Campaigns.start_date <= today, Campaigns.end_date >= today))).scalars().all():
        if league and c.league not in ("all", league):
            continue
        item = await _campaign_out(db, c)
        out.append({"campaign_id": c.id, "name": c.name, "end_date": c.end_date, "prize": c.prize, "prize_value": c.prize_value,
                    "lines": item["package"]})
    return out


async def running_quota(db: AsyncSession, campaign_id: int) -> Campaigns:
    """The quota campaign an order may be pinned to: running today (the order screen's list)."""
    c = await db.get(Campaigns, campaign_id)
    today = today_b().isoformat()
    if c is None or c.kind != "quota" or c.status != "active" or not (c.start_date <= today <= c.end_date):
        raise HTTPException(status_code=422, detail="حملة الكوتا غير جارية")
    return c


class PickIn(BaseModel):
    campaign_id: Optional[int] = None


async def _order_for_pick(db: AsyncSession, order_id: int, user: UserResponse, change: bool = False) -> Orders:
    """The order edit rules (routers/order_edits.py): a rep his own order while pending, anyone else an
    order in his scope with edit on orders; the campaign is fixed once the order is printed."""
    from routers.order_deliveries import _order_visible  # late: the orders routers are not needed at load

    o = await db.get(Orders, order_id)
    if o is None:
        raise HTTPException(status_code=404, detail="الطلبية غير موجودة")
    role = await resolve_user_role(db, user)
    if role == "rep":
        if o.user_id != str(user.id) or (change and o.status != "pending"):
            raise HTTPException(status_code=403, detail="تگدر تغيّر حملة طلبيتك بس وهي معلّقة")
    elif role not in (None, "admin"):
        if not await _order_visible(db, user, o) or (change and not await has_permission(db, role, "orders", "edit")):
            raise HTTPException(status_code=403, detail="هذا الطلب خارج نطاق صلاحياتك")
    if change and o.status in COUNTED_ORDER_STATUSES:
        raise HTTPException(status_code=409, detail="انطبعت الطلبية — حملتها ما تتغير")
    return o


@router.get("/order-pick/{order_id}")
async def get_order_pick(order_id: int, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    await _order_for_pick(db, order_id, current_user)
    cid = (await db.execute(select(Campaign_order_picks.campaign_id).where(Campaign_order_picks.order_id == order_id))).scalar_one_or_none()
    return {"campaign_id": cid}


@router.put("/order-pick/{order_id}")
async def set_order_pick(order_id: int, data: PickIn, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    """Pin an order to a quota campaign (or unpin it with null) - used when an order is edited."""
    await _order_for_pick(db, order_id, current_user, change=True)
    if data.campaign_id is not None:
        await running_quota(db, data.campaign_id)
    await db.execute(delete(Campaign_order_picks).where(Campaign_order_picks.order_id == order_id))
    if data.campaign_id is not None:
        db.add(Campaign_order_picks(order_id=order_id, campaign_id=data.campaign_id, picked_by=current_user.id))
    await db.commit()
    return {"campaign_id": data.campaign_id}


@router.get("/{campaign_id}")
async def get_campaign(campaign_id: int, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    return await _detail(db, await _campaign(db, campaign_id), current_user)


class RejectIn(BaseModel):
    pharmacy_id: int


@router.post("/{campaign_id}/reject-pharmacy")
async def reject_pharmacy(campaign_id: int, data: RejectIn, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    await _manager(db, current_user)
    c = await _campaign(db, campaign_id)
    if c.status == "final":
        raise HTTPException(status_code=409, detail="النتائج معتمدة — الحملة مقفلة")
    exists = (await db.execute(select(Campaign_rejections).where(Campaign_rejections.campaign_id == c.id,
                                                                 Campaign_rejections.pharmacy_id == data.pharmacy_id))).scalars().first()
    if exists is None:
        db.add(Campaign_rejections(campaign_id=c.id, pharmacy_id=data.pharmacy_id, rejected_by=current_user.id))
        await db.commit()
    return {"ok": True}


@router.post("/{campaign_id}/finalize")
async def finalize(campaign_id: int, db: AsyncSession = Depends(get_db), current_user: UserResponse = Depends(get_current_user)):
    await _manager(db, current_user)
    c = await _campaign(db, campaign_id)
    if c.status == "final":
        raise HTTPException(status_code=409, detail="النتائج معتمدة مسبقاً")
    if date.fromisoformat(c.end_date) >= today_b():
        raise HTTPException(status_code=409, detail="الحملة بعدها ما خلصت")
    st = await standings(db, c, await campaign_reps(db, c))
    db.add(Campaign_results(campaign_id=c.id, payload=json.dumps(st, ensure_ascii=False, default=str), approved_by=current_user.id))
    c.status, c.finalized_at = "final", datetime.now(timezone.utc)
    await db.commit()
    return await _detail(db, c, current_user)
