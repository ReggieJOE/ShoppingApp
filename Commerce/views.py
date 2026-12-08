from datetime import date
from functools import wraps
import logging

from django.contrib import messages
from django.contrib.auth import login, logout as auth_logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import Count, Max, Q, Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST
from django.core.paginator import Paginator
from .models import ABEvent, Cart, CartItem, Category, Order, OrderItem, Product
from .recommendations import get_ab_recommendations, invalidate_recommendations

from .forms import CheckoutForm, ProductForm, UserRegisterForm
from .models import Cart, CartItem, Category, Order, OrderItem, Product
from .recommendations import get_recommendations

logger = logging.getLogger(__name__)


class OutOfStock(Exception):
    """Raised inside checkout when the cart asks for more than is in stock."""


def staff_required(function):
    @wraps(function)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_staff:
            messages.error(request, 'Access denied. Admin privileges required.')
            return redirect('home')
        return function(request, *args, **kwargs)

    return wrapper


def home(request):
    categories = Category.objects.all()
    featured_products, rec_source, ab_variant, cache_hit = get_ab_recommendations(request, limit=8)

    request.ab_variant = ab_variant
    request.rec_cache_hit = cache_hit
    request.session['ab_variant'] = ab_variant

    ABEvent.objects.create(
        variant=ab_variant,
        event_type='impression',
        user=request.user if request.user.is_authenticated else None,
        session_key=request.session.session_key or '',
    )

    total_products = Product.objects.filter(stock__gt=0).count()

    return render(request, 'home.html', {
        'categories': categories,
        'featured_products': featured_products,
        'rec_source': rec_source,
        'ab_variant': ab_variant,
        'total_products': total_products,
    })


def product_list(request, category_id=None):
    category = None
    categories = Category.objects.all()
    products = Product.objects.filter(stock__gt=0).select_related('category')

    if category_id:
        category = get_object_or_404(Category, id=category_id)
        products = products.filter(category=category)

    query = request.GET.get('q', '').strip()
    if query:
        products = products.filter(
            Q(name__icontains=query) | Q(description__icontains=query)
        )

    sort = request.GET.get('sort', 'newest')
    sort_map = {
        'newest': '-id',
        'price_asc': 'price',
        'price_desc': '-price',
        'name': 'name',
    }
    products = products.order_by(sort_map.get(sort, '-id')).distinct()

    paginator = Paginator(products, 12)
    page_obj = paginator.get_page(request.GET.get('page'))

    return render(request, 'product_list.html', {
        'products': page_obj,
        'page_obj': page_obj,
        'categories': categories,
        'category': category,
        'query': query,
        'sort': sort,
        'total_products': Product.objects.filter(stock__gt=0).count(),
    })

def product_detail(request, product_id):
    product = get_object_or_404(Product, id=product_id)
    return render(request, 'product_detail.html', {'product': product})


def register(request):
    if request.user.is_authenticated:
        messages.info(request, 'You are already logged in!')
        return redirect('home')

    if request.method == 'POST':
        form = UserRegisterForm(request.POST)
        if form.is_valid():
            try:
                user = form.save()
                login(request, user)
                messages.success(request, f'Account created successfully! Welcome, {user.username}!')
                return redirect('home')
            except Exception:
                logger.exception('Error creating user account')
                messages.error(request, 'Could not create your account right now. Please try again.')
        else:
            for field, errors in form.errors.items():
                for error in errors:
                    messages.error(request, f'{field}: {error}')
    else:
        form = UserRegisterForm()

    return render(request, 'register_fixed.html', {'form': form})


@login_required
def view_cart(request):
    cart, _ = Cart.objects.get_or_create(user=request.user)
    return render(request, 'cart.html', {'cart': cart})


@login_required
@require_POST
def add_to_cart(request, product_id):
    product = get_object_or_404(Product, id=product_id)

    if product.stock < 1:
        messages.error(request, f'{product.name} is out of stock.')
        return redirect('product_detail', product_id=product.id)

    cart, _ = Cart.objects.get_or_create(user=request.user)
    item, created = CartItem.objects.get_or_create(
        cart=cart, product=product, defaults={'quantity': 1}
    )

    if not created:
        if item.quantity + 1 > product.stock:
            messages.error(request, f'Only {product.stock} of {product.name} in stock.')
            return redirect('view_cart')
        item.quantity += 1
        item.save()

    variant = request.session.get('ab_variant')
    if variant in ('control', 'treatment'):
        ABEvent.objects.create(
            variant=variant,
            event_type='add_to_cart',
            user=request.user,
            session_key=request.session.session_key or '',
            product=product,
    )

    messages.success(request, f'{product.name} added to cart!')
    return redirect('view_cart')


@login_required
@require_POST
def remove_from_cart(request, item_id):
    cart_item = get_object_or_404(CartItem, id=item_id, cart__user=request.user)
    cart_item.delete()
    messages.success(request, 'Item removed from cart!')
    return redirect('view_cart')


@login_required
@require_POST
def update_cart_item(request, item_id):
    cart_item = get_object_or_404(CartItem, id=item_id, cart__user=request.user)

    try:
        quantity = int(request.POST.get('quantity', 1))
    except (TypeError, ValueError):
        messages.error(request, 'Please enter a valid quantity.')
        return redirect('view_cart')

    if quantity < 1:
        cart_item.delete()
    elif quantity > cart_item.product.stock:
        messages.error(request, f'Only {cart_item.product.stock} of {cart_item.product.name} in stock.')
    else:
        cart_item.quantity = quantity
        cart_item.save()
    return redirect('view_cart')


@login_required
def checkout(request):
    cart = get_object_or_404(Cart, user=request.user)

    if not cart.items.exists():
        messages.error(request, 'Your cart is empty!')
        return redirect('view_cart')

    if request.method == 'POST':
        form = CheckoutForm(request.POST)
        if form.is_valid():
            try:
                with transaction.atomic():
                    items = list(cart.items.select_related('product').order_by('product_id'))

                    # Lock product rows in consistent ID order to prevent race conditions.
                    products = {
                        p.id: p
                        for p in Product.objects.select_for_update()
                        .filter(id__in=[i.product_id for i in items])
                        .order_by('id')
                    }

                    short = [
                        f'{i.product.name} (only {products[i.product_id].stock} left)'
                        for i in items
                        if i.quantity > products[i.product_id].stock
                    ]
                    if short:
                        raise OutOfStock(', '.join(short))

                    total = sum(products[i.product_id].price * i.quantity for i in items)
                    order = Order.objects.create(
                        user=request.user,
                        total_amount=total,
                        shipping_address=form.cleaned_data['shipping_address'],
                        payment_method=form.cleaned_data['payment_method'],
                        status='pending',
                    )

                    for item in items:
                        product = products[item.product_id]
                        OrderItem.objects.create(
                            order=order,
                            product=product,
                            quantity=item.quantity,
                            price=product.price,
                        )
                        product.stock -= item.quantity
                        product.save(update_fields=['stock'])

                    cart.items.all().delete()
                invalidate_recommendations(user_id=request.user.id)
                variant = request.session.get('ab_variant')
                if variant in ('control', 'treatment'):
                    ABEvent.objects.create(
                         variant=variant,
                         event_type='purchase',
                         user=request.user,
                        session_key=request.session.session_key or '',
    )
                messages.success(request, 'Order placed successfully!')
                return redirect('order_success', order_id=order.id)

            except OutOfStock as e:
                messages.error(request, f'Sorry, not enough stock for: {e}. Please update your cart.')
                return redirect('view_cart')
            except Exception:
                logger.exception('Checkout failed for user %s', request.user.pk)
                messages.error(request, 'Something went wrong while placing your order. Please try again.')
        else:
            messages.error(request, 'Please correct the errors below.')
    else:
        form = CheckoutForm()

    return render(request, 'checkout.html', {'cart': cart, 'form': form})


@login_required
def order_success(request, order_id):
    order = get_object_or_404(Order, id=order_id, user=request.user)
    return render(request, 'order_success.html', {'order': order})


@require_POST
def custom_logout(request):
    auth_logout(request)
    messages.success(request, 'Successfully logged out.')
    return redirect('home')


@login_required
@staff_required
def admin_dashboard(request):
    """Admin dashboard view."""
    try:
        total_orders = Order.objects.count()
        total_revenue = Order.objects.aggregate(total=Sum('total_amount'))['total'] or 0
        total_customers = User.objects.filter(is_staff=False).count()
        total_products = Product.objects.count()

        recent_orders = Order.objects.select_related('user').prefetch_related('items__product').order_by(
            '-created_at'
        )[:10]

        recent_users = User.objects.filter(is_staff=False).order_by('-date_joined')[:5]
        top_customers = User.objects.filter(
            order__isnull=False
        ).annotate(
            total_orders=Count('order'),
            total_spent=Sum('order__total_amount'),
        ).order_by('-total_spent')[:5]

        categories = Category.objects.all()
        active_carts = Cart.objects.count()
        today_orders = Order.objects.filter(created_at__date=date.today()).count()
        low_stock_products = Product.objects.filter(stock__lt=10)[:5]

        context = {
            'total_orders': total_orders,
            'total_revenue': total_revenue,
            'total_customers': total_customers,
            'total_products': total_products,
            'recent_orders': recent_orders,
            'recent_users': recent_users,
            'top_customers': top_customers,
            'categories': categories,
            'active_carts': active_carts,
            'today_orders': today_orders,
            'low_stock_products': low_stock_products,
        }
        return render(request, 'admin_dashboard.html', context)

    except Exception:
        logger.exception('Error loading admin dashboard')
        messages.error(request, 'Error loading dashboard. Please try again.')
        return redirect('home')


@login_required
@staff_required
def user_order_history(request, user_id):
    """View detailed order history for a specific user."""
    user_profile = get_object_or_404(User, id=user_id)
    orders = Order.objects.filter(user=user_profile).select_related('user').prefetch_related(
        'items__product'
    ).order_by('-created_at')

    total_orders = orders.count()
    total_spent = orders.aggregate(total=Sum('total_amount'))['total'] or 0
    avg_order_value = total_spent / total_orders if total_orders > 0 else 0

    context = {
        'user_profile': user_profile,
        'orders': orders,
        'total_orders': total_orders,
        'total_spent': total_spent,
        'avg_order_value': avg_order_value,
    }
    return render(request, 'admin/user_order_history.html', context)


@login_required
@staff_required
def customer_list(request):
    """View all customers with their order statistics."""
    customers = User.objects.filter(is_staff=False).annotate(
        total_orders=Count('order'),
        total_spent=Sum('order__total_amount'),
        last_order_date=Max('order__created_at'),
    ).order_by('-date_joined')

    return render(request, 'admin/customer_list.html', {'customers': customers})


@login_required
@staff_required
def order_history(request):
    """View all orders in the system."""
    try:
        orders = Order.objects.select_related('user').order_by('-created_at')
        status_filter = request.GET.get('status')
        if status_filter:
            orders = orders.filter(status=status_filter)

        total_orders = orders.count()
        total_revenue = orders.aggregate(total=Sum('total_amount'))['total'] or 0

        context = {
            'orders': orders,
            'total_orders': total_orders,
            'total_revenue': total_revenue,
        }
        return render(request, 'admin/order_history.html', context)

    except Exception:
        logger.exception('Error loading order history')
        messages.error(request, 'Error loading order history. Please try again.')
        return redirect('admin_dashboard')


@login_required
@staff_required
def admin_products(request):
    """Custom admin products view."""
    products = Product.objects.select_related('category').all()

    category_filter = request.GET.get('category')
    if category_filter:
        products = products.filter(category_id=category_filter)

    search_query = request.GET.get('search')
    if search_query:
        products = products.filter(
            Q(name__icontains=search_query) |
            Q(description__icontains=search_query)
        )

    categories = Category.objects.all()

    context = {
        'products': products,
        'categories': categories,
        'total_products': products.count(),
        'low_stock_products': products.filter(stock__lt=10).count(),
    }
    return render(request, 'admin/admin_products.html', context)


@login_required
@staff_required
def admin_product_detail(request, product_id=None):
    """Custom admin product detail view - handles both add and edit."""
    if product_id:
        product = get_object_or_404(Product, id=product_id)
        title = f'Edit Product: {product.name}'
    else:
        product = None
        title = 'Add New Product'

    if request.method == 'POST':
        form = ProductForm(request.POST, request.FILES, instance=product)
        if form.is_valid():
            saved_product = form.save()
            invalidate_recommendations()
            action = 'updated' if product_id else 'created'
            messages.success(request, f'Product "{saved_product.name}" {action} successfully!')
            return redirect('admin_products')
    else:
        form = ProductForm(instance=product)

    return render(request, 'admin/product_detail.html', {
        'product': product,
        'form': form,
        'title': title,
    })


@login_required
@staff_required
@require_POST
def admin_product_delete(request, product_id):
    product = get_object_or_404(Product, id=product_id)
    product_name = product.name
    product.delete()
    invalidate_recommendations()
    messages.success(request, f'Product "{product_name}" deleted successfully.')
    return redirect('admin_products')


@login_required
@staff_required
def full_admin(request):
    """Custom full admin interface."""
    context = {
        'total_products': Product.objects.count(),
        'total_orders': Order.objects.count(),
        'total_revenue': Order.objects.aggregate(total=Sum('total_amount'))['total'] or 0,
        'total_customers': User.objects.filter(is_staff=False).count(),
        'total_categories': Category.objects.count(),
        'recent_orders': Order.objects.select_related('user').order_by('-created_at')[:10],
        'recent_users': User.objects.filter(is_staff=False).order_by('-date_joined')[:5],
        'low_stock_products': Product.objects.filter(stock__lt=10)[:5],
        'pending_orders': Order.objects.filter(status='pending').count(),
        'completed_orders': Order.objects.filter(status='completed').count(),
    }
    return render(request, 'admin/full_admin.html', context)

@login_required
def customer_profile(request):
    if request.method == 'POST':
        request.user.first_name = request.POST.get('first_name', '').strip()
        request.user.last_name = request.POST.get('last_name', '').strip()
        request.user.email = request.POST.get('email', '').strip()
        request.user.save(update_fields=['first_name', 'last_name', 'email'])
        messages.success(request, 'Profile updated successfully.')
        return redirect('customer_profile')

    orders = Order.objects.filter(user=request.user)
    return render(request, 'profile.html', {
        'total_orders': orders.count(),
        'total_spent': orders.aggregate(total=Sum('total_amount'))['total'] or 0,
    })


@login_required
def my_orders(request):
    orders = (
        Order.objects.filter(user=request.user)
        .prefetch_related('items__product')
        .order_by('-created_at')
    )
    return render(request, 'my_orders.html', {'orders': orders})


INFO_PAGES = {
    'about': (
        'About ReggieMercy',
        'ReggieMercy is a Ghana-based online storefront delivering electronics, fashion, '
        'groceries, and everyday essentials with fast local fulfilment and personalised recommendations.',
    ),
    'contact': (
        'Contact Us',
        'Reach our support team in Accra via support@reggiemercy.com or +233 30 000 0000 '
        'Monday to Saturday, 8:00 AM – 6:00 PM GMT.',
    ),
    'shipping': (
        'Shipping Information',
        'Orders over GH₵ 50 qualify for free delivery within Greater Accra. '
        'Standard nationwide delivery takes 1–3 business days.',
    ),
    'returns': (
        'Returns & Refunds',
        'Unused items in original packaging may be returned within 30 days of delivery '
        'for a full refund or exchange.',
    ),
    'privacy': (
        'Privacy Policy',
        'We use your account details and order history strictly to fulfil orders and personalise '
        'your shopping experience. We never sell personal data to third parties.',
    ),
    'terms': (
        'Terms of Service',
        'All prices are listed in Ghana Cedis (GH₵). Stock is reserved at checkout and orders '
        'are confirmed once payment or cash-on-delivery verification is completed.',
    ),
}


def info_page(request, slug):
    if slug not in INFO_PAGES:
        from django.http import Http404
        raise Http404('Page not found')
    title, body = INFO_PAGES[slug]
    return render(request, 'info_page.html', {'page_title': title, 'page_body': body})


@login_required
@staff_required
def ab_experiments_dashboard(request):
    """Staff summary of Control vs. Treatment recommendation performance."""
    summary = []
    for variant, label in ABEvent.VARIANT_CHOICES:
        impressions = ABEvent.objects.filter(variant=variant, event_type='impression').count()
        add_to_carts = ABEvent.objects.filter(variant=variant, event_type='add_to_cart').count()
        purchases = ABEvent.objects.filter(variant=variant, event_type='purchase').count()
        atc_rate = (add_to_carts / impressions * 100) if impressions else 0
        conv_rate = (purchases / impressions * 100) if impressions else 0
        summary.append({
            'variant': variant,
            'label': label,
            'impressions': impressions,
            'add_to_carts': add_to_carts,
            'purchases': purchases,
            'atc_rate': round(atc_rate, 2),
            'conv_rate': round(conv_rate, 2),
        })
    return render(request, 'admin/ab_experiments.html', {'summary': summary})