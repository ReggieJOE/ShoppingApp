from django.db.models import Sum
from django.db.models.functions import Coalesce
from .models import Product, OrderItem


def trending_products(limit=8):
    """Best sellers across the whole shop. Used for new or logged-out users."""
    return list(
        Product.objects.filter(stock__gt=0)
        .annotate(units_sold=Coalesce(Sum('orderitem__quantity'), 0))
        .order_by('-units_sold', '-id')[:limit]
    )


def personalised_products(user, limit=8):
    """Products from the categories this user buys most, excluding what they own."""
    category_scores = (
        OrderItem.objects.filter(order__user=user)
        .values('product__category')
        .annotate(score=Sum('quantity'))
        .order_by('-score')
    )
    ranked = [row['product__category'] for row in category_scores]
    if not ranked:
        return []

    bought_ids = OrderItem.objects.filter(order__user=user).values_list('product_id', flat=True)

    candidates = (
        Product.objects.filter(category_id__in=ranked, stock__gt=0)
        .exclude(id__in=bought_ids)
        .annotate(units_sold=Coalesce(Sum('orderitem__quantity'), 0))
    )
    # favourite category first, then most popular inside each category
    ordered = sorted(candidates, key=lambda p: (ranked.index(p.category_id), -p.units_sold))
    return ordered[:limit]


def get_recommendations(user, limit=8):
    if user.is_authenticated:
        recs = personalised_products(user, limit)
        if recs:
            if len(recs) < limit:
                seen = {p.id for p in recs}
                bought = set(OrderItem.objects.filter(order__user=user)
                             .values_list('product_id', flat=True))
                filler = [p for p in trending_products(limit * 3)
                          if p.id not in seen and p.id not in bought]
                recs = recs + filler[:limit - len(recs)]
            return recs, 'personalised'
    return trending_products(limit), 'trending'