from decimal import Decimal
from django.core.cache import cache
from django.test import override_settings
from .models import ABEvent
from django.contrib.auth.models import AnonymousUser, User
from django.test import TestCase
from django.urls import reverse

from .models import Cart, CartItem, Category, Order, OrderItem, Product
from .recommendations import get_recommendations

PASSWORD = 'pw12345!test'


def make_product(category, name, stock=10, price='10.00'):
    return Product.objects.create(
        name=name, description='test product', price=Decimal(price),
        category=category, stock=stock,
    )


class CartTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('buyer', password=PASSWORD)
        self.client.login(username='buyer', password=PASSWORD)
        self.category = Category.objects.create(name='Electronics')
        self.phone = make_product(self.category, 'Phone', stock=2)

    def test_add_to_cart_rejects_get_requests(self):
        response = self.client.get(reverse('add_to_cart', args=[self.phone.id]))
        self.assertEqual(response.status_code, 405)
        self.assertFalse(CartItem.objects.exists())

    def test_add_to_cart_never_exceeds_stock(self):
        url = reverse('add_to_cart', args=[self.phone.id])
        for _ in range(3):  # stock is 2, so the third click must be refused
            self.client.post(url)
        self.assertEqual(CartItem.objects.get().quantity, 2)

    def test_out_of_stock_product_cannot_be_added(self):
        sold_out = make_product(self.category, 'Sold out', stock=0)
        self.client.post(reverse('add_to_cart', args=[sold_out.id]))
        self.assertFalse(CartItem.objects.filter(product=sold_out).exists())

    def test_invalid_quantity_does_not_crash(self):
        self.client.post(reverse('add_to_cart', args=[self.phone.id]))
        item = CartItem.objects.get()
        response = self.client.post(reverse('update_cart_item', args=[item.id]), {'quantity': 'abc'})
        self.assertEqual(response.status_code, 302)
        item.refresh_from_db()
        self.assertEqual(item.quantity, 1)

    def test_cannot_remove_another_users_cart_item(self):
        other = User.objects.create_user('other', password=PASSWORD)
        item = CartItem.objects.create(cart=Cart.objects.create(user=other), product=self.phone, quantity=1)
        response = self.client.post(reverse('remove_from_cart', args=[item.id]))
        self.assertEqual(response.status_code, 404)
        self.assertTrue(CartItem.objects.filter(id=item.id).exists())


class CheckoutTests(TestCase):
    DATA = {'shipping_address': '12 Test Street, Accra', 'payment_method': 'cash_on_delivery'}

    def setUp(self):
        self.user = User.objects.create_user('buyer', password=PASSWORD)
        self.client.login(username='buyer', password=PASSWORD)
        category = Category.objects.create(name='Electronics')
        self.ipad = make_product(category, 'iPad', stock=5, price='50.00')

    def fill_cart(self, quantity):
        cart = Cart.objects.create(user=self.user)
        CartItem.objects.create(cart=cart, product=self.ipad, quantity=quantity)

    def test_successful_checkout_reduces_stock_and_clears_cart(self):
        self.fill_cart(2)
        response = self.client.post(reverse('checkout'), self.DATA)
        order = Order.objects.get()
        self.assertRedirects(response, reverse('order_success', args=[order.id]))
        self.ipad.refresh_from_db()
        self.assertEqual(self.ipad.stock, 3)
        self.assertEqual(order.total_amount, Decimal('100.00'))
        self.assertFalse(CartItem.objects.exists())

    def test_checkout_blocks_overselling(self):
        self.fill_cart(6)  # only 5 in stock
        self.client.post(reverse('checkout'), self.DATA)
        self.ipad.refresh_from_db()
        self.assertEqual(self.ipad.stock, 5)          # stock untouched
        self.assertFalse(Order.objects.exists())      # no order created
        self.assertTrue(CartItem.objects.exists())    # cart kept so the user can fix it

    def test_order_success_page_is_private(self):
        self.fill_cart(1)
        self.client.post(reverse('checkout'), self.DATA)
        order = Order.objects.get()
        User.objects.create_user('intruder', password=PASSWORD)
        self.client.login(username='intruder', password=PASSWORD)
        response = self.client.get(reverse('order_success', args=[order.id]))
        self.assertEqual(response.status_code, 404)


class RecommendationTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('buyer', password=PASSWORD)
        self.electronics = Category.objects.create(name='Electronics')
        self.fashion = Category.objects.create(name='Fashion')
        self.e_products = [make_product(self.electronics, f'E{i}') for i in range(5)]
        self.f_products = [make_product(self.fashion, f'F{i}') for i in range(5)]

    def buy(self, product, quantity=1):
        order = Order.objects.create(
            user=self.user, total_amount=Decimal('10.00'),
            shipping_address='x', payment_method='cash_on_delivery',
        )
        OrderItem.objects.create(order=order, product=product, quantity=quantity, price=product.price)

    def test_anonymous_user_gets_trending(self):
        recs, source = get_recommendations(AnonymousUser())
        self.assertEqual(source, 'trending')
        self.assertEqual(len(recs), 8)

    def test_personalised_excludes_bought_and_leads_with_favourite_category(self):
        self.buy(self.e_products[0], quantity=3)
        recs, source = get_recommendations(self.user)
        self.assertEqual(source, 'personalised')
        self.assertNotIn(self.e_products[0], recs)
        self.assertEqual(recs[0].category, self.electronics)

    def test_list_is_filled_to_the_limit_without_duplicates(self):
        for product in self.e_products[:2]:
            self.buy(product)
        recs, _ = get_recommendations(self.user)
        self.assertEqual(len(recs), 8)
        self.assertEqual(len({p.id for p in recs}), 8)



class PerformanceAndTier2Tests(TestCase):
    def setUp(self):
        self.cat = Category.objects.create(name='Electronics')
        self.p1 = Product.objects.create(
            name='Alpha Phone', description='Fast phone', price=500, stock=10, category=self.cat
        )
        self.p2 = Product.objects.create(
            name='Beta Laptop', description='Light laptop', price=1200, stock=5, category=self.cat
        )
        self.user = User.objects.create_user(username='alice', password='Password123!')

    def test_perf_middleware_sets_headers_and_logs_impression(self):
        response = self.client.get(reverse('home'))
        self.assertEqual(response.status_code, 200)
        self.assertIn('X-Response-Time-Ms', response)
        self.assertIn('X-Memory-RSS-MB', response)
        self.assertIn('X-AB-Variant', response)
        self.assertEqual(ABEvent.objects.filter(event_type='impression').count(), 1)

    @override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}})
    def test_recommendations_cache_miss_then_hit(self):
        cache.clear()
        first = self.client.get(reverse('home'))
        second = self.client.get(reverse('home'))
        self.assertEqual(first['X-Rec-Cache'], 'MISS')
        self.assertEqual(second['X-Rec-Cache'], 'HIT')

    def test_product_search_and_sort(self):
        res = self.client.get(reverse('product_list'), {'q': 'Laptop', 'sort': 'price_asc'})
        self.assertContains(res, 'Beta Laptop')
        self.assertNotContains(res, 'Alpha Phone')

    def test_my_orders_requires_login_and_loads(self):
        self.assertEqual(self.client.get(reverse('my_orders')).status_code, 302)
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(reverse('my_orders')).status_code, 200)