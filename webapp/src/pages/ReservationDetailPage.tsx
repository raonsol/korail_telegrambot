import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useEffect, useState } from 'react'
import { useLocation, useParams } from 'react-router-dom'
import { Api, type Reservation } from '../api'
import { useAuth } from '../auth'
import { ErrorBox, TicketSkeleton } from '../components/Feedback'
import { Icon } from '../components/Icon'
import { Layout } from '../components/Layout'
import { ticketTone } from '../components/ReservationCard'
import { TickNumber, flashClass, useStatusFlash } from '../components/Motion'
import { StatusBadge } from '../components/StatusBadge'
import { RouteLine, Ticket } from '../components/Ticket'
import { PickedTrains } from '../components/TrainPicker'
import {
  KORAIL_PAYMENT_URL,
  SEAT_SUMMARY,
  displayStatus,
  formatDate,
  formatDateTime,
  parseResultText,
  relativeTime,
  trainNumber,
  trainSummary,
  type ResultInfo,
} from '../format'
import { useTransitionNavigate } from '../navigation'
import { getPushState, subscribePush, type PushState } from '../push'

export function ReservationDetailPage() {
  const { id = '' } = useParams()
  const go = useTransitionNavigate()
  const location = useLocation()
  const queryClient = useQueryClient()
  const justCreated = Boolean((location.state as { created?: boolean } | null)?.created)

  const query = useQuery({
    queryKey: ['reservation', id],
    queryFn: () => Api.reservation(id),
    // 목록에서 들어오면 목록의 값으로 바로 그림 (화면 전환 중 승차권이 이어지도록), 오래됐으면 다시 조회
    initialData: () => listedReservation(queryClient, id)?.data,
    initialDataUpdatedAt: () => listedReservation(queryClient, id)?.updatedAt,
    refetchInterval: (q) => (q.state.data?.is_active ? 15_000 : false),
  })

  const cancel = useMutation({
    mutationFn: () => Api.cancelReservation(id),
    onSuccess: (reservation) => {
      queryClient.setQueryData(['reservation', id], reservation)
      queryClient.invalidateQueries({ queryKey: ['reservations'] })
    },
  })

  const korailCancel = useMutation({
    mutationFn: () => Api.cancelKorailReservation(id),
    onSuccess: (reservation) => {
      queryClient.setQueryData(['reservation', id], reservation)
      queryClient.invalidateQueries({ queryKey: ['reservations'] })
    },
  })

  const r = query.data
  const info = r?.status === 'success' ? parseResultText(r.result_text) : {}
  // 위 승차권에 열차·시각·운임이 다 나오면 결과 원문은 되풀이하지 않음 (안내문이거나 못 읽었을 때만 표시)
  const rawResult = info.trainNo && info.depTime && info.fare ? null : r?.result_text
  // 결제 기한: 서버가 받은 값이 있으면 그것, 없으면 결과 문구에서 읽은 시각
  const payBy = r?.pay_deadline ? formatDateTime(r.pay_deadline) : info.payBy

  return (
    <Layout title="예약 상세" back>
      {query.isPending ? (
        <TicketSkeleton label="예약을 불러오는 중" />
      ) : query.isError || !r ? (
        <ErrorBox error={query.error ?? '예약을 찾을 수 없습니다.'} />
      ) : (
        <div className="kb-stack">
          <DetailTicket
            reservation={r}
            info={info}
            payBy={payBy}
            fresh={query.isFetchedAfterMount}
          />

          {justCreated && r.is_active && <PushPrompt />}

          {r.status === 'success' && r.korail_cancelled_at && (
            <section className="kb-card kb-result-card kb-result-card--cancelled">
              <h2>코레일 예약을 취소했습니다</h2>
              {rawResult && <p className="kb-result-text">{rawResult}</p>}
              <p className="kb-hint">{formatDateTime(r.korail_cancelled_at)}에 취소함</p>
            </section>
          )}

          {r.status === 'success' && r.waitlisted && !r.korail_cancelled_at && (
            <section className="kb-card kb-card--success kb-result-card">
              <h2>예약대기를 신청했습니다</h2>
              {rawResult && <p className="kb-result-text">{rawResult}</p>}
              <p className="kb-small">
                <strong>아직 좌석이 확보된 것은 아닙니다.</strong> 좌석이 배정되면 코레일이
                알려주며, 안내받은 기한 안에 결제해야 합니다.
              </p>
              <p className="kb-hint">
                신청 내역 확인/취소: 코레일톡 앱 오른쪽 상단 메뉴 → 승차권 예매 → 예약 승차권
                조회/취소
              </p>
            </section>
          )}

          {r.status === 'success' && !r.waitlisted && !r.korail_cancelled_at && (
            <section className="kb-card kb-card--success kb-result-card">
              <h2>예약에 성공했습니다</h2>
              {rawResult && <p className="kb-result-text">{rawResult}</p>}
              {r.include_nearby && (
                <p className="kb-hint">
                  인근역 포함 예약입니다. 실제 출발·도착역을 확인하세요.
                </p>
              )}
              {r.korail_paid_at ? (
                <p className="kb-small">
                  <strong>결제를 마쳤습니다.</strong> 승차권은 코레일톡 앱이나 내 승차권에서
                  확인하세요.
                </p>
              ) : (
                <>
                  <p className="kb-small">
                    <strong>
                      {payBy
                        ? `${payBy}까지 결제하지 않으면 예약이 취소됩니다.`
                        : '20분 안에 결제하지 않으면 예약이 취소됩니다.'}
                    </strong>
                  </p>
                  <a
                    className="kb-btn kb-btn--primary kb-btn--block"
                    href={KORAIL_PAYMENT_URL}
                    target="_blank"
                    rel="noreferrer"
                  >
                    코레일 홈페이지에서 결제하기
                  </a>
                  <p className="kb-hint">
                    코레일톡 앱: 오른쪽 상단 메뉴 → 승차권 예매 → 예약 승차권 조회/취소
                  </p>
                </>
              )}
            </section>
          )}

          {(r.status === 'failed' || r.status === 'error') && r.error && (
            <div className="kb-error" role="alert">
              {r.error}
            </div>
          )}

          {r.trains.length > 0 && (
            <section className="kb-card">
              <h2>
                {r.is_active ? '찾고 있는 차편' : '고른 차편'} {r.trains.length}편
              </h2>
              <PickedTrains
                trains={r.trains}
                route={{ src: r.src_station, dst: r.dst_station }}
                hit={info.trainNo && trainNumber(info.trainNo.split(' ').pop()!)}
              />
            </section>
          )}

          <section className="kb-card">
            <dl className="kb-summary">
              <dt>열차</dt>
              <dd>{r.train_type_label}</dd>
              <dt>좌석</dt>
              <dd>{SEAT_SUMMARY[r.seat_type]}</dd>
              <dt>예약대기</dt>
              <dd>{r.allow_waitlist ? '사용' : '사용 안 함'}</dd>
              <dt>인근역</dt>
              <dd>{r.include_nearby ? '포함' : '포함 안 함'}</dd>
              {r.korail_rsv_id && (
                <>
                  <dt>예약번호</dt>
                  <dd className="kb-num">{r.korail_rsv_id}</dd>
                </>
              )}
              <dt>시작</dt>
              <dd>
                {formatDateTime(r.created_at)} ({r.origin === 'web' ? '웹' : '텔레그램'})
              </dd>
              {r.finished_at && (
                <>
                  <dt>종료</dt>
                  <dd>{formatDateTime(r.finished_at)}</dd>
                </>
              )}
            </dl>
          </section>

          <ErrorBox error={cancel.error} />
          <ErrorBox error={korailCancel.error} />

          {r.korail_cancellable && (
            <button
              className="kb-btn kb-btn--danger kb-btn--block kb-detail-action"
              disabled={korailCancel.isPending}
              onClick={() => {
                if (
                  window.confirm(
                    r.waitlisted
                      ? '코레일에서 이 예약대기를 취소할까요?'
                      : '코레일에서 이 예약을 취소할까요? 취소한 좌석은 되돌릴 수 없습니다.',
                  )
                )
                  korailCancel.mutate()
              }}
            >
              {korailCancel.isPending
                ? '코레일에서 취소하는 중…'
                : r.waitlisted
                  ? '코레일 예약대기 취소'
                  : '코레일 예약 취소'}
            </button>
          )}

          {r.is_active ? (
            <button
              className="kb-btn kb-btn--danger kb-btn--block kb-detail-action"
              disabled={cancel.isPending}
              onClick={() => {
                if (window.confirm('이 예약 작업을 취소할까요?')) cancel.mutate()
              }}
            >
              {cancel.isPending ? '취소하는 중…' : '예약 작업 취소'}
            </button>
          ) : (
            <button
              className="kb-btn kb-btn--block kb-detail-action"
              onClick={() => go('/new', { state: { prefill: r } })}
            >
              <Icon name="refresh" size={18} /> 같은 조건으로 다시 예약
            </button>
          )}
        </div>
      )}
    </Layout>
  )
}

/** 상태에 따라 용지 색이 바뀌는 상단 승차권 */
function DetailTicket({
  reservation: r,
  info,
  payBy,
  fresh,
}: {
  reservation: Reservation
  info: ResultInfo
  payBy?: string
  /** 이 화면에서 서버에 새로 물어본 값인지 (목록 캐시로 먼저 그린 값이 아니라) */
  fresh: boolean
}) {
  const flash = useStatusFlash(displayStatus(r), fresh)
  const stubRight =
    r.status === 'success' && r.korail_cancelled_at
      ? `${formatDateTime(r.korail_cancelled_at)} 코레일 취소`
      : r.status === 'queued'
      ? '시작 대기'
      : r.is_active
        ? `${relativeTime(r.updated_at)} 갱신`
        : r.status === 'success' && r.waitlisted
          ? '예약대기 신청'
          : r.status === 'success' && r.korail_paid_at
            ? '결제 완료'
            : r.status === 'success' && payBy
              ? `결제 기한 ${payBy}`
              : `${formatDateTime(r.finished_at ?? r.updated_at)} 종료`

  return (
    <Ticket
      shared
      className={flashClass(flash)}
      tone={ticketTone(r, 'brand')}
      stub={
        <>
          <span>
            시도{' '}
            <b className="kb-num">
              <TickNumber value={r.attempts}>{r.attempts.toLocaleString()}회</TickNumber>
            </b>
          </span>
          <span>{stubRight}</span>
        </>
      }
    >
      <div className="kb-ticket__head">
        <span className="kb-caption kb-caption--strong">
          {formatDate(r.dep_date)} · {info.trainNo ?? r.train_type_label}
        </span>
        <StatusBadge
          status={r.status}
          waitlisted={r.waitlisted}
          korailCancelled={Boolean(r.korail_cancelled_at)}
        />
      </div>
      <RouteLine
        size="lg"
        // 인근역 포함 예약은 실제로 탄 역을 보여 줌 (결과 문구에서 읽음)
        from={(r.include_nearby && info.depStation) || r.src_station}
        to={(r.include_nearby && info.arrStation) || r.dst_station}
        fromTime={info.depTime}
        toTime={info.arrTime}
        status={displayStatus(r)}
      />
      <div className="kb-ticket__window--detail">
        <span className="kb-caption">{info.fare ? '운임' : r.trains.length > 0 ? '차편' : '출발 시각 범위'}</span>
        <span className="kb-num">{info.fare ?? trainSummary(r)}</span>
      </div>
    </Ticket>
  )
}

/** 목록 캐시(홈, 관리자 전체 예약)에 있는 이 예약 */
function listedReservation(
  queryClient: ReturnType<typeof useQueryClient>,
  id: string,
): { data: Reservation; updatedAt: number } | undefined {
  for (const [key, list] of queryClient.getQueriesData<Reservation[]>({ queryKey: ['reservations'] })) {
    const found = Array.isArray(list) ? list.find((r) => r.id === id) : undefined
    if (found) return { data: found, updatedAt: queryClient.getQueryState(key)?.dataUpdatedAt ?? 0 }
  }
  return undefined
}

/** 예약 직후 알림 권한 요청 (맥락 없이 앱 진입 시 요청하지 않음) */
function PushPrompt() {
  const { me } = useAuth()
  const [state, setState] = useState<PushState | null>(null)
  const [error, setError] = useState<unknown>(null)

  useEffect(() => {
    getPushState().then(setState)
  }, [])

  if (!me?.push_enabled || !me.push_public_key || state !== 'unsubscribed') return null

  return (
    <div className="kb-card kb-notice">
      <Icon name="bell" />
      <div>
        <strong>예약 결과를 알림으로 받으세요</strong>
        <p className="kb-hint">앱을 닫아도 예약 성공/실패를 바로 알려드립니다.</p>
        <ErrorBox error={error} />
      </div>
      <button
        className="kb-btn kb-btn--sm kb-btn--primary"
        onClick={async () => {
          try {
            setState(await subscribePush(me.push_public_key!))
          } catch (e) {
            setError(e)
          }
        }}
      >
        알림 켜기
      </button>
    </div>
  )
}
