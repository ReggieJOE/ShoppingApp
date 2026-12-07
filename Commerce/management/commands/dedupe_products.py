from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Count
from Commerce.models import Product, OrderItem, CartItem


class Command(BaseCommand):
    help = "Remove duplicate products (same name), keeping the copy that has an image and orders."

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true',
                            help='Actually delete. Without this flag it only prints a plan.')

    @transaction.atomic
    def handle(self, *args, **options):
        apply = options['apply']
        names = (Product.objects.values('name')
                 .annotate(n=Count('id')).filter(n__gt=1)
                 .values_list('name', flat=True))
        removed = 0
        for name in names:
            products = list(Product.objects.filter(name=name))
            # keep: has image, then most orders, then lowest id
            products.sort(
                key=lambda p: (bool(p.image),
                               OrderItem.objects.filter(product=p).count(),
                               -p.id),
                reverse=True)
            keeper, extras = products[0], products[1:]
            for extra in extras:
                self.stdout.write(f"{name}: keep #{keeper.id}, remove #{extra.id}")
                if apply:
                    OrderItem.objects.filter(product=extra).update(product=keeper)
                    CartItem.objects.filter(product=extra).update(product=keeper)
                    extra.delete()
                removed += 1
        mode = "Removed" if apply else "DRY RUN, nothing deleted. Would remove"
        self.stdout.write(self.style.SUCCESS(f"{mode} {removed} duplicate products."))