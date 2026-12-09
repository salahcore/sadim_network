import csv
import io
import json
from datetime import date, timedelta
from flask import (
    Response,
    abort,
    render_template,
    request,
    session,
    stream_with_context,
    redirect,
    url_for,
    flash,
)
from app.db.sadim_db import get_db_connection
from app.routes.admin.admin import admin_bp
from app.utlis.login_required import login_required
from app.utlis.permissions import admin_required
from app.models.ai_quota import AIQuota


AI_CONVERSATIONS_PER_PAGE = 50


def _conversation_filters():
    filters = {
        'query': request.args.get('q', '').strip()[:200],
        'status': request.args.get('status', '').strip(),
        'user_id': request.args.get('user_id', '').strip(),
        'date_from': request.args.get('date_from', '').strip(),
        'date_to': request.args.get('date_to', '').strip(),
    }
    if filters['status'] and filters['status'] not in {'success', 'fallback'}:
        abort(400, description='حالة المحادثة غير صالحة.')
    if filters['user_id']:
        if not filters['user_id'].isdigit():
            abort(400, description='معرف المستخدم غير صالح.')
        user_id = int(filters['user_id'])
        if user_id < 1 or user_id > 2147483647:
            abort(400, description='معرف المستخدم غير صالح.')

    parsed_dates = {}
    for key in ('date_from', 'date_to'):
        if not filters[key]:
            parsed_dates[key] = None
            continue
        try:
            parsed_dates[key] = date.fromisoformat(filters[key])
        except ValueError:
            abort(400, description='صيغة التاريخ غير صالحة.')
    if (
        parsed_dates['date_from']
        and parsed_dates['date_to']
        and parsed_dates['date_from'] > parsed_dates['date_to']
    ):
        abort(400, description='نطاق التاريخ غير صالح.')
    if parsed_dates['date_to'] == date.max:
        abort(400, description='نطاق التاريخ غير صالح.')

    clauses = []
    params = []
    if filters['query']:
        pattern = f"%{filters['query']}%"
        clauses.append("""(
            u.username ILIKE %s OR u.name ILIKE %s OR c.title ILIKE %s
            OR EXISTS (
                SELECT 1 FROM ai_messages search_message
                WHERE search_message.conversation_id = c.id
                  AND to_tsvector('simple', search_message.content)
                      @@ plainto_tsquery('simple', %s)
            )
        )""")
        params.extend([pattern] * 3)
        params.append(filters['query'])
    if filters['status']:
        clauses.append('c.status = %s')
        params.append(filters['status'])
    if filters['user_id']:
        clauses.append('c.user_id = %s')
        params.append(int(filters['user_id']))
    if parsed_dates['date_from']:
        clauses.append('c.created_at >= %s')
        params.append(parsed_dates['date_from'])
    if parsed_dates['date_to']:
        clauses.append('c.created_at < %s')
        params.append(parsed_dates['date_to'] + timedelta(days=1))

    return filters, ' AND '.join(clauses) if clauses else 'TRUE', params


def _csv_safe(value):
    if value is None:
        return ''
    if hasattr(value, 'isoformat'):
        return value.isoformat()
    value = str(value)
    if value.lstrip().startswith(('=', '+', '-', '@', '\t', '\r')):
        return "'" + value
    return value


@admin_bp.route('/ai-conversations')
@login_required
@admin_required
def ai_conversations():
    filters, where_sql, params = _conversation_filters()
    page = max(request.args.get('page', 1, type=int) or 1, 1)
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        cur.execute(
            f"""SELECT COUNT(*)
                FROM ai_conversations c
                LEFT JOIN users u ON u.id = c.user_id
                WHERE {where_sql}""",
            tuple(params),
        )
        conversation_total = cur.fetchone()[0]
        pages = max(
            (conversation_total + AI_CONVERSATIONS_PER_PAGE - 1)
            // AI_CONVERSATIONS_PER_PAGE,
            1,
        )
        page = min(page, pages)
        offset = (page - 1) * AI_CONVERSATIONS_PER_PAGE
        cur.execute(
            f"""SELECT c.id, c.title, c.created_at, c.updated_at,
                       u.id, u.username, u.name, c.status,
                       COALESCE(m.message_count, 0) AS message_count,
                       c.visitor_id,
                       m.last_message_at
                FROM ai_conversations c
                LEFT JOIN users u ON u.id = c.user_id
                LEFT JOIN (
                    SELECT conversation_id, COUNT(*) AS message_count,
                           MAX(created_at) AS last_message_at
                    FROM ai_messages
                    GROUP BY conversation_id
                ) m ON m.conversation_id = c.id
                WHERE {where_sql}
                ORDER BY COALESCE(m.last_message_at, c.updated_at) DESC, c.id DESC
                LIMIT %s OFFSET %s""",
            (*params, AI_CONVERSATIONS_PER_PAGE, offset),
        )
        rows = cur.fetchall()
        cur.execute("""SELECT COUNT(*) FILTER (WHERE created_at::date = CURRENT_DATE),
                   COUNT(*) FILTER (WHERE created_at >= CURRENT_DATE - INTERVAL '7 days'),
                   COUNT(*) FILTER (WHERE status = 'success'), COUNT(*) FILTER (WHERE status = 'fallback')
                   FROM ai_conversations""")
        today, week, successful, fallback = cur.fetchone()
        total = successful + fallback
        stats = {'today': today, 'week': week, 'successful': successful, 'fallback': fallback,
             'failure_rate': round((fallback / total) * 100, 1) if total else 0}
        return render_template(
            'dashboard/ai_conversations.html',
            conversations=rows,
            query=filters['query'],
            status=filters['status'],
            user_id=filters['user_id'],
            date_from=filters['date_from'],
            date_to=filters['date_to'],
            page=page,
            pages=pages,
            total=conversation_total,
            stats=stats,
        )
    finally:
        conn.close()


@admin_bp.route('/ai-conversations/export.csv')
@login_required
@admin_required
def ai_conversations_export():
    filters, where_sql, params = _conversation_filters()
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute(
            """INSERT INTO audit_logs
               (actor_user_id, action, target_type, ip, metadata)
               VALUES (%s, 'ai.conversations.export', 'ai_conversation', %s, %s)""",
            (
                session['user_id'],
                request.remote_addr,
                json.dumps({
                    'user_id': filters['user_id'] or None,
                    'status': filters['status'] or None,
                    'date_from': filters['date_from'] or None,
                    'date_to': filters['date_to'] or None,
                }),
            ),
        )
        conn.commit()
        cur.execute(
            f"""SELECT c.id,
                       COALESCE(u.username, 'زائر ' || LEFT(c.visitor_id, 8), 'زائر'),
                       COALESCE(u.name, ''), c.title, c.created_at,
                       message_stats.last_message_at,
                       c.status, COALESCE(message_stats.message_count, 0),
                       m.role, m.created_at, m.content
                FROM ai_conversations c
                LEFT JOIN users u ON u.id = c.user_id
                LEFT JOIN (
                    SELECT conversation_id, COUNT(*) AS message_count,
                           MAX(created_at) AS last_message_at
                    FROM ai_messages
                    GROUP BY conversation_id
                ) message_stats ON message_stats.conversation_id = c.id
                LEFT JOIN ai_messages m ON m.conversation_id = c.id
                WHERE {where_sql}
                ORDER BY COALESCE(message_stats.last_message_at, c.updated_at) DESC,
                         c.id DESC, m.created_at ASC""",
            tuple(params),
        )
    except Exception:
        cur.close()
        conn.close()
        raise

    def generate_csv():
        try:
            output = io.StringIO()
            writer = csv.writer(output)
            writer.writerow([
                'معرف المحادثة',
                'اسم المستخدم',
                'الاسم',
                'عنوان المحادثة',
                'تاريخ الإنشاء',
                'تاريخ آخر رسالة',
                'الحالة',
                'عدد الرسائل',
                'دور الرسالة',
                'تاريخ الرسالة',
                'محتوى الرسالة',
            ])
            yield '\ufeff' + output.getvalue()
            output.seek(0)
            output.truncate(0)
            while True:
                batch = cur.fetchmany(500)
                if not batch:
                    break
                for row in batch:
                    writer.writerow([_csv_safe(value) for value in row])
                yield output.getvalue()
                output.seek(0)
                output.truncate(0)
        finally:
            cur.close()
            conn.close()

    return Response(
        stream_with_context(generate_csv()),
        mimetype='text/csv',
        headers={
            'Content-Disposition': 'attachment; filename="sadeem-ai-conversations.csv"',
            'Cache-Control': 'no-store',
        },
    )


@admin_bp.route('/ai-conversations/<int:conversation_id>')
@login_required
@admin_required
def ai_conversation(conversation_id):
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        cur.execute("SELECT c.id, c.title, c.created_at, c.updated_at, u.id, u.username, u.name, c.visitor_id FROM ai_conversations c LEFT JOIN users u ON u.id = c.user_id WHERE c.id = %s", (conversation_id,))
        conversation = cur.fetchone()
        if not conversation:
            return render_template('dashboard/ai_conversation.html', conversation=None, messages=[]), 404
        cur.execute("INSERT INTO audit_logs (actor_user_id, action, target_type, target_id, ip, metadata) VALUES (%s, 'ai.conversation.view', 'ai_conversation', %s, %s, %s)", (session['user_id'], conversation_id, request.remote_addr, json.dumps({'user_id': conversation[4], 'visitor_id': conversation[7]})))
        cur.execute("SELECT role, content, created_at, model, tools_invoked FROM ai_messages WHERE conversation_id = %s ORDER BY created_at", (conversation_id,))
        messages = cur.fetchall()
        conn.commit()
        return render_template('dashboard/ai_conversation.html', conversation=conversation, messages=messages)
    finally:
        conn.close()


@admin_bp.route('/ai-users/<int:user_id>')
@login_required
@admin_required
def ai_user_profile(user_id):
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        cur.execute("SELECT id, username, name, email, created_at, last_login FROM users WHERE id = %s", (user_id,))
        user = cur.fetchone()
        if not user:
            return render_template('dashboard/ai_user_profile.html', user=None, conversations=[], knowledge=[], stats={}), 404
        cur.execute("SELECT id, title, created_at, updated_at FROM ai_conversations WHERE user_id = %s ORDER BY updated_at DESC", (user_id,))
        conversations = cur.fetchall()
        cur.execute("SELECT key, value, confidence, updated_at FROM ai_user_knowledge WHERE user_id = %s ORDER BY updated_at DESC", (user_id,))
        knowledge = cur.fetchall()
        cur.execute("SELECT COUNT(*), COALESCE(SUM(input_tokens), 0), COALESCE(SUM(output_tokens), 0) FROM ai_usage WHERE user_id = %s", (user_id,))
        row = cur.fetchone()
        stats = {'requests': row[0], 'input_tokens': row[1], 'output_tokens': row[2]}
        cur.execute("INSERT INTO audit_logs (actor_user_id, action, target_type, target_id, ip, metadata) VALUES (%s, 'ai.user_profile.view', 'user', %s, %s, %s)", (session['user_id'], user_id, request.remote_addr, json.dumps({'conversation_count': len(conversations)})))
        conn.commit()
        return render_template('dashboard/ai_user_profile.html', user=user, conversations=conversations, knowledge=knowledge, stats=stats)
    finally:
        conn.close()


@admin_bp.route('/ai-quotas')
@login_required
@admin_required
def ai_quotas():
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        cur.execute("""
            SELECT u.id, u.username, u.name, u.email,
                   COUNT(DISTINCT aq.id) as quota_count,
                   COALESCE(SUM(CASE WHEN aq.is_unlimited THEN 0 ELSE aq.quota_limit END), 0) as total_limits,
                   COUNT(DISTINCT au.id) as usage_today
            FROM users u
            LEFT JOIN ai_quotas aq ON aq.user_id = u.id
            LEFT JOIN ai_usage au ON au.user_id = u.id AND au.created_at::date = CURRENT_DATE
            WHERE u.role != 'admin'
            GROUP BY u.id, u.username, u.name, u.email
            ORDER BY u.id DESC
            LIMIT 100
        """)
        users = cur.fetchall()
        return render_template('dashboard/ai_quotas.html', users=users)
    finally:
        conn.close()


@admin_bp.route('/ai-quotas/<int:user_id>', methods=['GET', 'POST'])
@login_required
@admin_required
def ai_quota_edit(user_id):
    from app.models.user import User
    user = User.get_by_id(user_id)
    if not user:
        flash('المستخدم غير موجود.', 'error')
        return redirect(url_for('admin.ai_quotas'))

    if request.method == 'POST':
        quota_key = request.form.get('quota_key', '').strip()
        quota_limit = request.form.get('quota_limit', type=int)
        period = request.form.get('period', 'daily').strip()
        is_unlimited = request.form.get('is_unlimited') == 'on'
        if quota_key and quota_limit is not None:
            AIQuota.set_quota(user_id, quota_key, quota_limit, period, is_unlimited)
            flash('تم تحديث الحد.', 'success')
        return redirect(url_for('admin.ai_quota_edit', user_id=user_id))

    quotas = AIQuota.get_user_quotas(user_id)
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        cur.execute("""
            SELECT event_type, COUNT(*), COALESCE(SUM(input_tokens), 0), COALESCE(SUM(output_tokens), 0)
            FROM ai_usage WHERE user_id = %s AND created_at::date = CURRENT_DATE
            GROUP BY event_type
        """, (user_id,))
        usage_today = cur.fetchall()
    finally:
        conn.close()

    return render_template('dashboard/ai_quota_edit.html', user=user, quotas=quotas, usage_today=usage_today)
