"""Alert email rendering.

Plain Python f-strings rather than Jinja2.  There are two templates and they are
not user-authored, so a template engine would add a dependency, a filesystem
lookup and an injection surface to solve a problem we do not have.  If templates
ever become customer-editable, Jinja2 with autoescaping is the right move —
behind this same function signature.

Every interpolated value is escaped for the HTML part.  The values include a
vehicle name and a route name, which are user-supplied strings: an operator who
names a truck ``<script>...`` must not get script execution in a colleague's
mail client.
"""

from __future__ import annotations

from datetime import datetime
from html import escape

from app.services.email.provider import OutboundEmail, EmailAddress


def _fmt_metres(value: float) -> str:
    return f"{value / 1000:.2f} km" if value >= 1000 else f"{value:.0f} m"


def _fmt_time(value: datetime) -> str:
    return value.strftime("%Y-%m-%d %H:%M:%S UTC")


def render_route_deviation_email(
    *,
    recipients: list[EmailAddress],
    organization_name: str,
    vehicle_name: str,
    vehicle_device_code: str,
    route_name: str | None,
    distance_meters: float,
    threshold_meters: float,
    latitude: float,
    longitude: float,
    detected_at: datetime,
    trip_id: str,
    dashboard_url: str | None = None,
) -> OutboundEmail:
    subject = (
        f"[{organization_name}] Route deviation: {vehicle_device_code} is "
        f"{_fmt_metres(distance_meters)} off route"
    )

    map_link = f"https://www.openstreetmap.org/?mlat={latitude}&mlon={longitude}#map=15/{latitude}/{longitude}"
    route_label = route_name or "(unnamed route)"

    text_body = f"""Route deviation detected

Vehicle:     {vehicle_name} ({vehicle_device_code})
Planned route: {route_label}
Distance off route: {_fmt_metres(distance_meters)} (threshold {_fmt_metres(threshold_meters)})
Position:    {latitude:.6f}, {longitude:.6f}
Detected at: {_fmt_time(detected_at)}
Trip:        {trip_id}

Map: {map_link}
{f"Dashboard: {dashboard_url}" if dashboard_url else ""}

You are receiving this because you are subscribed to fleet alerts for
{organization_name}. One email is sent per deviation episode: you will not be
emailed again for this excursion, only if the vehicle returns to the route and
deviates a second time.
"""

    # Inline styles only: every mail client strips <style> blocks differently,
    # and a table layout is still the only thing that renders consistently.
    html_body = f"""<!doctype html>
<html><body style="margin:0;padding:24px;background:#f5f6f8;font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;color:#1a1a1a;">
  <table role="presentation" width="100%" style="max-width:560px;margin:0 auto;background:#ffffff;border-radius:8px;border:1px solid #e3e5e8;">
    <tr><td style="padding:20px 24px;border-bottom:3px solid #d93b3b;">
      <div style="font-size:12px;letter-spacing:.08em;text-transform:uppercase;color:#d93b3b;font-weight:600;">Route deviation</div>
      <div style="font-size:20px;font-weight:600;margin-top:4px;">{escape(vehicle_name)} &mdash; {_fmt_metres(distance_meters)} off route</div>
    </td></tr>
    <tr><td style="padding:20px 24px;">
      <table role="presentation" width="100%" style="font-size:14px;border-collapse:collapse;">
        <tr><td style="padding:6px 0;color:#6b7280;width:150px;">Vehicle</td><td style="padding:6px 0;font-weight:500;">{escape(vehicle_name)} ({escape(vehicle_device_code)})</td></tr>
        <tr><td style="padding:6px 0;color:#6b7280;">Planned route</td><td style="padding:6px 0;">{escape(route_label)}</td></tr>
        <tr><td style="padding:6px 0;color:#6b7280;">Distance off route</td><td style="padding:6px 0;font-weight:600;color:#d93b3b;">{_fmt_metres(distance_meters)}</td></tr>
        <tr><td style="padding:6px 0;color:#6b7280;">Threshold</td><td style="padding:6px 0;">{_fmt_metres(threshold_meters)}</td></tr>
        <tr><td style="padding:6px 0;color:#6b7280;">Position</td><td style="padding:6px 0;"><a href="{escape(map_link)}" style="color:#2563eb;">{latitude:.6f}, {longitude:.6f}</a></td></tr>
        <tr><td style="padding:6px 0;color:#6b7280;">Detected at</td><td style="padding:6px 0;">{escape(_fmt_time(detected_at))}</td></tr>
      </table>
      {f'<p style="margin:20px 0 0;"><a href="{escape(dashboard_url)}" style="display:inline-block;background:#1f2937;color:#fff;text-decoration:none;padding:10px 18px;border-radius:6px;font-size:14px;">Open dashboard</a></p>' if dashboard_url else ''}
    </td></tr>
    <tr><td style="padding:16px 24px;background:#fafbfc;border-top:1px solid #e3e5e8;font-size:12px;color:#6b7280;line-height:1.5;">
      One email is sent per deviation episode for {escape(organization_name)}.
      You will not be emailed again for this excursion &mdash; only if the vehicle
      returns to the route and then deviates again.
    </td></tr>
  </table>
</body></html>"""

    return OutboundEmail(
        to=recipients,
        subject=subject,
        text_body=text_body,
        html_body=html_body,
        headers={
            # Groups an episode's mail in threaded clients and gives operators a
            # stable handle to filter on.
            "X-Fleet-Alert-Type": "ROUTE_DEVIATION",
            "X-Fleet-Trip-Id": trip_id,
        },
    )
