import os

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError

from Commerce.models import Product


class Command(BaseCommand):
    help = 'Load the demo catalog on an empty database and create an admin user from environment variables.'

    def handle(self, *args, **options):
        if Product.objects.exists():
            self.stdout.write('Products already exist, skipping catalog load.')
        else:
            try:
                call_command('loaddata', 'catalog')
                self.stdout.write(self.style.SUCCESS('Demo catalog loaded.'))
            except CommandError as exc:
                self.stdout.write(self.style.WARNING(f'Could not load catalog fixture: {exc}'))

        username = os.environ.get('ADMIN_USERNAME')
        password = os.environ.get('ADMIN_PASSWORD')
        if username and password:
            User = get_user_model()
            if User.objects.filter(username=username).exists():
                self.stdout.write(f'Admin user "{username}" already exists.')
            else:
                User.objects.create_superuser(
                    username=username,
                    email=os.environ.get('ADMIN_EMAIL', ''),
                    password=password,
                )
                self.stdout.write(self.style.SUCCESS(f'Admin user "{username}" created.'))
        else:
            self.stdout.write('ADMIN_USERNAME / ADMIN_PASSWORD not set, skipping admin creation.')