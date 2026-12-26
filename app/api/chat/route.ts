import { NextRequest, NextResponse } from 'next/server';
import { AiAgentError, callAiAgent } from '@/lib/ai/agent-client';
import { AuthorizationError, requireAuthenticatedUser } from '@/lib/auth/authorization';

export const dynamic = 'force-dynamic';
export const runtime = 'nodejs';

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

export async function POST(request: NextRequest) {
  try {
    const body = await request.json();
    const question = typeof body?.question === 'string' ? body.question.trim() : '';
    if (!question || question.length > 4000) {
      return NextResponse.json(
        { success: false, message: 'Câu hỏi phải từ 1 đến 4000 ký tự' },
        { status: 422 }
      );
    }

    const requestId = crypto.randomUUID();
    const tenantId = process.env.CORE_AI_TENANT_ID || 'vnua';
    let userId: number | null = null;
    try {
      userId = (await requireAuthenticatedUser(request)).id;
    } catch (error) {
      if (!(error instanceof AuthorizationError)) throw error;
    }
    const rawForwarded = request.headers.get('x-forwarded-for') || request.headers.get('x-real-ip');
    const clientIp = rawForwarded ? rawForwarded.split(',')[0].trim() : '127.0.0.1';

    // core-ai keys chat memory by this id, so only unguessable UUIDs are accepted.
    const conversationId =
      typeof body?.conversation_id === 'string' && UUID_RE.test(body.conversation_id.trim())
        ? body.conversation_id.trim().toLowerCase()
        : crypto.randomUUID();

    const upstream = await callAiAgent(
      '/v1/chat',
      {
        method: 'POST',
        signal: request.signal,
        headers: {
          Accept: 'text/event-stream',
          'X-Forwarded-For': clientIp,
        },
        body: JSON.stringify({
          message: question,
          conversation_id: conversationId,
          client_ip: clientIp,
          history: Array.isArray(body?.messages) ? body.messages.slice(-6) : [],
          locale: 'vi-VN',
          channel: 'web',
          pii_confirmed: body?.pii_confirmed === true,
        }),
      },
      { requestId, tenantId, userId }
    );

    return new Response(upstream.body, {
      status: upstream.status,
      headers: {
        'Content-Type': upstream.headers.get('content-type') || 'text/event-stream; charset=utf-8',
        'Cache-Control': 'no-cache, no-transform',
        Connection: 'keep-alive',
        'X-Accel-Buffering': 'no',
        'X-Request-ID': upstream.headers.get('x-request-id') || requestId,
      },
    });
  } catch (error) {
    if (error instanceof AiAgentError) {
      return NextResponse.json({ success: false, message: error.message }, { status: error.statusCode });
    }
    console.error('Lỗi gateway AI:', error);
    return NextResponse.json({ success: false, message: 'AI Agent tạm thời không khả dụng' }, { status: 502 });
  }
}
