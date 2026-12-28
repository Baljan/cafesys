# -*- coding: utf-8 -*-
from django.urls import path

from . import blipp, views

from slack_bolt.adapter.django import SlackRequestHandler
from .slack import app

handler = SlackRequestHandler(app=app)


urlpatterns = (
    path("", views.home, name="home"),  # name needed for login redirect
    path("baljan", views.cafe_baljan, name="cafe_baljan"),
    path("byttan", views.cafe_byttan, name="cafe_byttan"),
    path("baljan/<int:year>/<int:week>", views.cafe_baljan, name="cafe_baljan"),
    path("byttan/<int:year>/<int:week>", views.cafe_byttan, name="cafe_byttan"),
    path("staff", views.staff_homepage, name="staff_homepage"),
    path(
        "signup/delete/<int:pk>/<path:redir>", views.delete_signup, name="delete_signup"
    ),
    path(
        "callduty/delete/<int:pk>/<path:redir>",
        views.delete_callduty,
        name="delete_callduty",
    ),
    path(
        "tradable/toggle/<int:pk>/<path:redir>",
        views.toggle_tradable,
        name="toggle_tradable",
    ),
    path("day/<slug:day>", views.day_shifts, name="day_shifts"),
    path("semester", views.semester, name="semester"),
    path("semester/<slug:name>", views.semester, name="semester"),
    path("semester/<slug:name>/<int:loc>", views.semester, name="semester"),
    path("admin-semester", views.admin_semester, name="admin_semester"),
    path("admin-semester/<slug:name>", views.admin_semester, name="admin_semester"),
    path("profile", views.profile, name="profile"),
    path("card-id", views.card_id, name="card_id"),
    path("card-id/<str:signed_rfid>", views.card_id, name="card_id"),
    path("credits", views.credits, name="credits"),
    path("credits/<slug:code>", views.credits, name="credits"),
    path("orders", views.OrderListView.as_view(), name="orders"),
    path("user/<int:who>", views.see_user),
    path("utmaning", views.coffee_challenge, name="coffee_challenge"),
    path("utmaning/<str:day>", views.coffee_challenge_day, name="coffee_challenge_day"),
    path(
        "utmaning/<str:day>/status",
        views.coffee_challenge_status,
        name="coffee_challenge_status",
    ),
    path(
        "utmaning/<str:day>/ta-bort",
        views.coffee_challenge_delete,
        name="coffee_challenge_delete",
    ),
    path("group/<str:group_name>", views.see_group, name="group"),
    path("search-person", views.search_person, name="search_person"),
    path(
        "job-opening/<slug:semester_name>/projector",
        views.job_opening_projector,
        name="job_opening_projector",
    ),
    path("job-opening/<slug:semester_name>", views.job_opening, name="job_opening"),
    path(
        "call-duty/<int:year>/<int:week>", views.call_duty_week, name="call_duty_week"
    ),
    path("call-duty", views.call_duty_overview, name="call_duty_overview"),
    path(
        "call-duty/update-week",
        views.call_duty_update_week,
        name="call_duty_update_week",
    ),
    path(
        "ical/user/<slug:private_key>/baljan.ics",
        views.user_calendar,
        name="user_calendar",
    ),
    path("high-score/<int:location>", views.high_score, name="high_score"),
    path("high-score", views.high_score, name="high_score"),
    path("skarm", views.skarm, name="skarm"),
    path("skarm/data", views.skarm_data, name="skarm_data"),
    path("bestallning", views.orderFromUs, name="order_from_us"),
    path(
        "bestallning/<str:token>",
        views.catering_order_status,
        name="catering_order_status",
    ),
    path(
        "bestallning/<str:token>/kalender.ics",
        views.catering_order_calendar,
        name="catering_order_calendar",
    ),
    path(
        "bestallningar",
        views.CateringOrderListView.as_view(),
        name="catering_orders",
    ),
    path("bestallningar/idag", views.catering_today, name="catering_today"),
    path(
        "bestallningar/extrabestallning",
        views.catering_extra_order,
        name="catering_extra_order",
    ),
    path(
        "bestallningar/extrabestallning/pdf",
        views.catering_extra_order_pdf,
        name="catering_extra_order_pdf",
    ),
    path(
        "bestallningar/fakturering",
        views.catering_invoicing,
        name="catering_invoicing",
    ),
    path("bestallningar/<int:pk>", views.catering_order, name="catering_order"),
    path(
        "bestallningar/<int:pk>/utlamning",
        views.catering_handout,
        name="catering_handout",
    ),
    path(
        "bestallningar/<int:pk>/aterlamning",
        views.catering_return,
        name="catering_return",
    ),
    path(
        "bestallningar/<int:pk>/aterlamning/allt",
        views.catering_return_all,
        name="catering_return_all",
    ),
    path(
        "bestallningar/<int:pk>/fakturaunderlag",
        views.catering_invoice_basis,
        name="catering_invoice_basis",
    ),
    path(
        "trade/take/<int:signup_pk>/<path:redir>", views.trade_take, name="take_signup"
    ),
    path(
        "trade/accept/<int:request_pk>/<path:redir>",
        views.trade_accept,
        name="accept_trade",
    ),
    path(
        "trade/deny/<int:request_pk>/<path:redir>", views.trade_deny, name="deny_trade"
    ),
    path("incoming-ivr-call", views.incoming_ivr_call),
    path("incoming-call", views.incoming_call),
    path("post-call/<int:location>", views.post_call),
    path("post-call", views.post_call, {"location": 0}),
    path("incoming-sms", views.incoming_sms),
    path("consent", views.consent, name="consent"),
    path("do-blipp", views.do_blipp),
    path("blipp/schedule", blipp.schedule, name="blipp_schedule"),
    path("blipp/admin", blipp.admin_overview, name="blipp_admin"),
    path(
        "blipp/admin/schedule",
        blipp.admin_schedule_create,
        name="blipp_admin_schedule",
    ),
    path(
        "blipp/admin/schedule/<int:pk>",
        blipp.admin_schedule_entry,
        name="blipp_admin_schedule_entry",
    ),
    path("blipp/admin/files", blipp.admin_file_upload, name="blipp_admin_files"),
    path("blipp/admin/themes", blipp.admin_theme_save, name="blipp_admin_themes"),
    path(
        "blipp/admin/themes/<int:pk>",
        blipp.admin_theme_delete,
        name="blipp_admin_theme",
    ),
    path("blipp/admin/blipps/<int:pk>", blipp.admin_blipp, name="blipp_admin_blipp"),
    path(
        "blipp/admin/blipps/<int:pk>/reload",
        blipp.admin_blipp_reload,
        name="blipp_admin_reload",
    ),
    # Google
    path("google/pubsub", views.Google.pubsub),
    path("handle-interactivity", views.slack_events_handler),
    path("integrity", views.integrity, name="integrity"),
    path("stripe/events", views.Stripe.events),
    path(
        "stripe/checkout/create", views.Stripe.create_checkout, name="checkout-create"
    ),
    path(
        "stripe/checkout/success",
        views.Stripe.success_checkout,
        name="checkout-success",
    ),
    path(
        "stripe/checkout/cancel",
        views.Stripe.cancel_checkout,
        name="checkout-cancel",
    ),
    # FIXME: These three above should be under like /webhooks/{google,slack,stripe} for cleanliness
    path(
        "semester-shifts/<slug:sem_name>", views.semester_shifts, name="semester_shifts"
    ),
    path("styrelsen", views.styrelsen, name="styrelsen"),
    path("stats/heatmap", views.stats_order_heatmap, name="stats_order_heatmap"),
    path("stats/blipp", views.stats_blipp, name="stats_blipp"),
    path(
        "stats/active-users",
        views.stats_active_blipp_users,
        name="stats_active_blipp_users",
    ),
    path("bookkeep", views.bookkeep_view, name="bookkeep"),
    path("wrapped", views.wrapped_data, name="wrapped"),
)
