import hashlib

from django.conf import settings
from django.core.cache import cache
from django.db.models import Sum
from django.db.models.functions import Coalesce

from .models import OrderItem, Product

CACHE_TTL_SECONDS = 300
TRENDING_CACHE_KEY = 'recs:trending:{limit}'
USER_CACHE_KEY = 'recs:user:{user_id}:{limit}'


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
    ordered = sorted(candidates, key=lambda p: (ranked.index(p.category_id), -p.units_sold))
    return ordered[:limit]


def get_recommendations(user, limit=8):
    if user.is_authenticated:
        recs = personalised_products(user, limit)
        if recs:
            if len(recs) < limit:
                seen = {p.id for p in recs}
                bought = set(
                    OrderItem.objects.filter(order__user=user).values_list('product_id', flat=True)
                )
                filler = [
                    p for p in trending_products(limit * 3)
                    if p.id not in seen and p.id not in bought
                ]
                recs = recs + filler[:limit - len(recs)]
            return recs, 'personalised'
    return trending_products(limit), 'trending'


def assign_ab_variant(request):
    """Deterministically assign a user/session to 'control' or 'treatment'."""
    override = request.GET.get('ab')
    if override in ('control', 'treatment') and (settings.DEBUG or request.user.is_staff):
        return override

    if request.user.is_authenticated:
        bucket_key = f'user:{request.user.id}'
    else:
        if not request.session.session_key:
            request.session.create()
        bucket_key = f'session:{request.session.session_key}'

    digest = hashlib.sha256(bucket_key.encode('utf-8')).hexdigest()
    return 'treatment' if int(digest[:8], 16) % 2 == 0 else 'control'


def get_ab_recommendations(request, limit=8):
    """
    Serve cached recommendations according to the assigned A/B variant.
    Returns (products, rec_source, ab_variant, cache_hit).
    """
    variant = assign_ab_variant(request)

    if variant == 'control' or not request.user.is_authenticated:
        key = TRENDING_CACHE_KEY.format(limit=limit)
        cached = cache.get(key)
        if cached is not None:
            return cached, 'trending', variant, True
        products = trending_products(limit)
        cache.set(key, products, CACHE_TTL_SECONDS)
        return products, 'trending', variant, False

    key = USER_CACHE_KEY.format(user_id=request.user.id, limit=limit)
    cached = cache.get(key)
    if cached is not None:
        products, rec_source = cached
        return products, rec_source, variant, True

    products, rec_source = get_recommendations(request.user, limit=limit)
    cache.set(key, (products, rec_source), CACHE_TTL_SECONDS)
    return products, rec_source, variant, False


def invalidate_recommendations(user_id=None, limit=8):
    """Clear stale recommendation caches after checkouts or catalogue edits."""
    cache.delete(TRENDING_CACHE_KEY.format(limit=limit))
    if user_id is not None:
        cache.delete(USER_CACHE_KEY.format(user_id=user_id, limit=limit))