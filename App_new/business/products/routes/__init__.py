# -*- coding: utf-8 -*-
"""
统一产品管理路由
"""

from .products_routes import products_bp
from . import cruise_routes  # noqa: F401  邮轮路由挂在 products_bp 上

__all__ = ['products_bp']
