"""产品中心「旅游配套」的筛选：国家、地区、代理公司"""

from collections import Counter

from sqlalchemy import inspect, text

from App_new.exts import db
from App_new.business.products.models import ProductCategory, ProductsUnified
from App_new.business.projects.models.project import CustomerCompany

NO_AGENT = 'none'


def _agent_ids():
    """旅游产品ID → 代理公司ID

    统一产品表里旧产品的 supplier_id 是换表前的编号，会对到不相干的客户，不能用。
    以 package_products.supplier_id 为准，没填时再看遗留的 company_id 字段（模型里没有，个别库可能也没有）。
    """
    columns = {c['name'] for c in inspect(db.engine).get_columns('package_products')}
    agent = 'COALESCE(supplier_id, company_id)' if 'company_id' in columns else 'supplier_id'
    return dict(db.session.execute(text(f'SELECT id, {agent} FROM package_products')).all())


def tour_filters(args, show_agent=True):
    """解析筛选参数，返回 (查询条件列表, 页面要用的选项和当前值)；show_agent=False 时不提供代理公司"""
    country = args.get('country', '')
    region = args.get('region', '').strip()
    agent = args.get('agent', '').strip() if show_agent else ''

    rows = db.session.query(ProductsUnified.id, ProductsUnified.country, ProductsUnified.city,
                            ProductsUnified.ext_table_id).filter_by(product_category=ProductCategory.TOUR).all()

    # 地区按国家分组；国家变了、原来的地区不属于它时忽略地区
    regions = {}
    for row in rows:
        if row.country and row.city:
            regions.setdefault(row.country, Counter())[row.city] += 1
    if country and region not in regions.get(country, {}):
        region = ''

    conditions = []
    if region:
        conditions.append(ProductsUnified.city == region)

    agents, agent_names, unassigned = [], {}, 0
    if show_agent:
        ids = _agent_ids()
        names = {c.id: c.company_name for c in CustomerCompany.query.filter(
            CustomerCompany.id.in_({i for i in ids.values() if i}))}
        by_product = {row.id: ids.get(row.ext_table_id) for row in rows}
        by_product = {pid: cid if cid in names else None for pid, cid in by_product.items()}
        counts = Counter(by_product.values())
        unassigned = counts.pop(None, 0)
        agents = sorted(((str(cid), names[cid], n) for cid, n in counts.items()), key=lambda a: a[1])
        agent_names = {pid: names[cid] for pid, cid in by_product.items() if cid}
        if agent:
            conditions.append(ProductsUnified.id.in_(
                [pid for pid, cid in by_product.items() if (str(cid) if cid else NO_AGENT) == agent]))

    return conditions, {
        'countries': sorted(Counter(row.country for row in rows if row.country).items(), key=lambda c: (-c[1], c[0])),
        'regions': {c: sorted(r.items(), key=lambda x: (-x[1], x[0])) for c, r in sorted(regions.items())},
        'agents': agents, 'unassigned': unassigned, 'agent_names': agent_names, 'show_agent': show_agent,
        'region': region, 'agent': agent,
        'query': {k: v for k, v in (('region', region), ('agent', agent)) if v},
    }
