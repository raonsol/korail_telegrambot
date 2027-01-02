import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Fragment, useEffect, useRef, useState } from 'react'
import { useLocation } from 'react-router-dom'
import {
  Api,
  type Reservation,
  type ReservationInput,
  type Station,
  type Train,
  type TrainType,
} from '../api'
import { ErrorBox } from '../components/Feedback'
import { Icon } from '../components/Icon'
import { Layout } from '../components/Layout'
import { SeatPicker } from '../components/SeatPicker'
import { TrainTag } from '../components/StatusBadge'
import { Dialog, Sheet } from '../components/Sheet'
import { Switch } from '../components/Switch'
import {
  MAX_TRAINS,
  PickedTrains,
  TrainPicker,
  TrainPickerFooter,
  trainKey,
  useTrainList,
  type PickedTrain,
  type TrainFilter,
} from '../components/TrainPicker'
import {
  SEAT_SUMMARY,
  compactToIso,
  formatDate,
  kstNow,
  seatSelectionFrom,
  toSeatType,
  type SeatSelection,
} from '../format'
import { SHARED_TICKET_CLASS } from '../motion'
import { useTransitionNavigate } from '../navigation'
import { recentStations, rememberStations } from '../storage'

/** 서버 검증(core/schemas.py MAX_DAYS_AHEAD)과 같은 범위 - 코레일은 2개월 이내 열차만 판매 */
const MAX_DAYS_AHEAD = 60

/** 검색 전에 보여 줄 주요 역 (최근 이용 역 다음에) */
const MAJOR_STATIONS = ['서울', '용산', '광명', '오송', '대전', '동대구', '부산', '광주송정', '강릉']

type Field = 'src' | 'dst' | 'date' | 'trains' | 'seat'

const FIELD_ORDER: Field[] = ['src', 'dst', 'date', 'trains', 'seat']

const SHEET_TITLES: Record<Field, string> = {
  src: '출발역',
  dst: '도착역',
  date: '출발일',
  trains: '차편 선택',
  seat: '좌석',
}

const NEXT_LABELS: Record<Field, string> = {
  src: '출발역 선택',
  dst: '도착역 선택',
  date: '출발일 선택',
  trains: '차편 선택',
  seat: '좌석 선택',
}

interface Draft {
  src: string
  dst: string
  date: string | null // YYYY-MM-DD (KST)
  /** 고른 차편 (고른 순서 = 우선순위) */
  trains: PickedTrain[]
  /** 차편 목록 조건 */
  train: TrainType
  nearby: boolean
  from: string
  seat: SeatSelection
  seatDone: boolean
  waitlist: boolean
}

const EMPTY_SEAT: SeatSelection = { general: true, special: false, priority: 'general' }

/** 차편 목록을 처음 열 때의 시각 (오늘이면 지금부터) */
function defaultFrom(date: string | null, today: string): string {
  return date === today ? '0000' : '0900'
}

function initialDraft(prefill: Reservation | undefined, now: { date: string; time: string }): Draft {
  if (!prefill) {
    return {
      src: '서울',
      dst: '',
      date: now.date,
      trains: [],
      train: 'KTX',
      nearby: false,
      from: defaultFrom(now.date, now.date),
      seat: EMPTY_SEAT,
      seatDone: false,
      waitlist: false,
    }
  }
  // "같은 조건으로 다시 예약" — 이미 출발한 차편은 빼고, 지난 날짜면 날짜와 차편을 다시 고름
  const prefillDate = compactToIso(prefill.dep_date)
  const date = prefillDate >= now.date ? prefillDate : null
  const time = now.time.replace(':', '')
  return {
    src: prefill.src_station,
    dst: prefill.dst_station,
    date,
    trains: date ? prefill.trains.filter((t) => date > now.date || t.dep_time > time) : [],
    train: prefill.train_type,
    nearby: prefill.include_nearby,
    from: defaultFrom(date, now.date),
    seat: seatSelectionFrom(prefill.seat_type),
    seatDone: true,
    waitlist: prefill.allow_waitlist,
  }
}

function pad2(n: number) {
  return String(n).padStart(2, '0')
}

export function NewReservationPage() {
  const go = useTransitionNavigate()
  const location = useLocation()
  const queryClient = useQueryClient()
  const prefill = (location.state as { prefill?: Reservation } | null)?.prefill

  const now = kstNow()
  const today = now.date
  const maxDate = kstNow(MAX_DAYS_AHEAD).date

  const [draft, setDraft] = useState<Draft>(() => initialDraft(prefill, now))
  const [sheet, setSheet] = useState<Field | null>(null)
  // 차편을 눌렀는데 역·날짜가 비어 그것부터 고르는 중 (고르면 닫지 않고 차편 목록까지 이어짐)
  const [towardTrains, setTowardTrains] = useState(false)
  // 시트가 열린 채 다음 단계로 넘어간 직후에는 선택을 무시 (두 번 누른 탭이 새 목록의 버튼에 들어가지 않게)
  const advancedAt = useRef(0)
  const justAdvanced = () => performance.now() - advancedAt.current < 300
  // 차편이 저절로 빠지거나 더 고를 수 없는 이유 (다음 조작 때 사라짐)
  const [notice, setNotice] = useState<string | null>(null)
  const [waitInfoOpen, setWaitInfoOpen] = useState(false)
  const [formError, setFormError] = useState<string | null>(null)
  const update = (patch: Partial<Draft>) => {
    setDraft((d) => ({ ...d, ...patch }))
    setFormError(null)
    setNotice(null)
  }
  /** 구간·날짜가 바뀌면 고른 차편을 비움 (다른 날·구간의 열차를 예약하지 않도록) */
  const updateTrip = (patch: Partial<Pick<Draft, 'src' | 'dst' | 'date'>>) => {
    const next = { ...draft, ...patch }
    if (next.src === draft.src && next.dst === draft.dst && next.date === draft.date) return
    update({ ...patch, trains: [], from: defaultFrom(next.date, today) })
    if (draft.trains.length > 0) {
      setNotice(`${next.date === draft.date ? '역이' : '출발일이'} 바뀌어 고른 차편을 비웠습니다.`)
    }
  }

  const seatType = toSeatType(draft.seat)
  const seatFilled = draft.seatDone && seatType !== null
  const filled: Record<Field, boolean> = {
    src: draft.src !== '',
    dst: draft.dst !== '',
    date: draft.date !== null,
    trains: draft.trains.length > 0,
    seat: seatFilled,
  }
  const filledCount = FIELD_ORDER.filter((f) => filled[f]).length
  const ready = filledCount === FIELD_ORDER.length
  const nextField = FIELD_ORDER.find((f) => !filled[f])
  // 코레일 예약대기는 일반실 기준이라 특실만 예약에는 쓸 수 없음
  const waitlistAvailable = seatType !== 'special_only'

  const filter: TrainFilter | null =
    draft.src && draft.dst && draft.date
      ? {
          date: draft.date,
          src: draft.src,
          dst: draft.dst,
          train: draft.train,
          nearby: draft.nearby,
          from: draft.from,
        }
      : null
  const list = useTrainList(sheet === 'trains' ? filter : null)
  // 좌석 현황은 목록에 보이는 최신 값으로
  const listed = new Map(list.trains.map((t) => [trainKey(t), t]))
  const picked = draft.trains.map((t) => listed.get(trainKey(t)) ?? t)

  const toggleTrain = (train: PickedTrain) => {
    if (justAdvanced()) return
    const key = trainKey(train)
    if (draft.trains.some((t) => trainKey(t) === key)) {
      update({ trains: draft.trains.filter((t) => trainKey(t) !== key) })
    } else if (draft.trains.length >= MAX_TRAINS) {
      setNotice(`${MAX_TRAINS}편까지 고를 수 있습니다. 하나를 빼고 골라주세요.`)
    } else {
      update({ trains: [...draft.trains, train] })
    }
  }

  const changeFilter = (patch: Partial<Pick<Draft, 'train' | 'nearby' | 'from'>>) => {
    const next = { ...draft, ...patch }
    // 목록 조건에 맞지 않게 된 차편은 선택에서도 뺌
    const trains = draft.trains.filter(
      (t) =>
        (next.train === 'ALL' || t.train_type.startsWith('KTX')) &&
        (next.nearby ||
          ((t.dep_station ?? next.src) === next.src && (t.arr_station ?? next.dst) === next.dst)),
    )
    update({ ...patch, trains })
    const dropped = draft.trains.length - trains.length
    if (dropped > 0) setNotice(`조건에 맞지 않는 차편 ${dropped}편을 선택에서 뺐습니다.`)
  }

  // 차편 목록은 구간과 날짜를 알아야 조회할 수 있음
  const beforeTrains = (['src', 'dst', 'date'] as const).filter((f) => !filled[f])

  const openSheet = (key: Field) => {
    setNotice(null)
    const detour = key === 'trains' && beforeTrains.length > 0
    setTowardTrains(detour)
    setSheet(detour ? beforeTrains[0] : key)
  }
  const closeSheet = () => setSheet(null)
  /** 역·날짜를 고른 뒤: 차편으로 가던 중이면 다음 빈 칸이나 차편 목록으로, 아니면 닫음 */
  const pickTrip = (field: 'src' | 'dst' | 'date', value: string) => {
    if (justAdvanced()) return
    updateTrip({ [field]: value })
    if (towardTrains) {
      advancedAt.current = performance.now()
      setSheet(beforeTrains.find((f) => f !== field) ?? 'trains')
    } else closeSheet()
  }

  const create = useMutation({
    mutationFn: (input: ReservationInput) => Api.createReservation(input),
    onSuccess: (reservation) => {
      rememberStations(reservation.src_station, reservation.dst_station)
      queryClient.setQueryData(['reservation', reservation.id], reservation)
      queryClient.invalidateQueries({ queryKey: ['reservations'] })
      go(`/r/${reservation.id}`, { replace: true, state: { created: true } })
    },
  })

  const submit = () => {
    if (!ready || draft.date === null) return
    const current = kstNow()
    if (draft.date < current.date) {
      setFormError('출발일이 지났습니다. 출발일을 다시 선택해주세요.')
      return
    }
    create.mutate({
      dep_date: draft.date,
      src_station: draft.src,
      dst_station: draft.dst,
      trains: draft.trains.map((t) => ({
        train_no: t.train_no,
        train_type: t.train_type,
        dep_time: t.dep_time,
        arr_time: t.arr_time,
        dep_station: t.dep_station,
        arr_station: t.arr_station,
      })),
      train_type: draft.train,
      seat_type: seatType ?? 'general',
      allow_waitlist: waitlistAvailable && draft.waitlist,
      include_nearby: draft.nearby,
    })
  }

  const reset = () => {
    // 열차 종류는 유지
    update({
      src: '',
      dst: '',
      date: today,
      trains: [],
      nearby: false,
      from: defaultFrom(today, today),
      seat: EMPTY_SEAT,
      seatDone: false,
      waitlist: false,
    })
  }

  const rows: { field: Field; label: string; value: string | null }[] = [
    {
      field: 'date',
      label: '출발일',
      value: draft.date ? formatDate(draft.date.replaceAll('-', '')) : null,
    },
    {
      field: 'trains',
      label: '차편',
      value: draft.trains.length > 0 ? `${draft.trains.length}편 선택` : null,
    },
    { field: 'seat', label: '좌석', value: seatFilled ? SEAT_SUMMARY[seatType!] : null },
  ]

  return (
    <Layout
      title="새 예약"
      back
      actions={
        <button className="kb-btn kb-btn--ghost kb-btn--sm" onClick={reset}>
          초기화
        </button>
      }
      footer={
        <>
          {(formError || create.error) && <ErrorBox error={formError ?? create.error} />}
          {ready ? (
            <button
              className="kb-btn kb-btn--primary kb-btn--lg kb-btn--block"
              disabled={create.isPending}
              onClick={submit}
            >
              {create.isPending ? '시작하는 중…' : `${draft.trains.length}편으로 예약 시작`}
            </button>
          ) : (
            <button
              className="kb-btn kb-btn--primary kb-btn--lg kb-btn--block"
              onClick={() => nextField && openSheet(nextField)}
            >
              {nextField && NEXT_LABELS[nextField]}
            </button>
          )}
          <span className="kb-fineprint">결제는 예약 후 20분 안에 코레일에서 직접 해야 합니다.</span>
        </>
      }
    >
      <div className="kb-stack kb-stack--loose">
        <p className="kb-guide" role="status">
          {notice ??
            (ready
              ? draft.trains.length > 1
                ? '번호가 앞선 차편부터 확인해 자리가 나는 1편만 예약합니다.'
                : '승차권을 확인하고 예약을 시작하세요.'
              : '승차권의 빈 칸을 눌러 채워주세요.')}
        </p>

        <div
          className={`kb-ticket kb-ticket-form ${SHARED_TICKET_CLASS}${ready ? ' kb-ticket--brand' : ''}`}
        >
          <div className="kb-ticket__paper">
            <div className="kb-ticket__main">
              <div className="kb-ticket__head">
                <TrainTag
                  reservation={{
                    train_type: draft.train,
                    train_type_label: draft.train === 'KTX' ? 'KTX' : '모든 열차',
                  }}
                />
                <span className="kb-caption">코레일봇 예약 조건</span>
              </div>

              <div className="kb-ticket-form__route">
                <StopButton
                  label="출발"
                  value={draft.src}
                  open={sheet === 'src'}
                  onClick={() => openSheet('src')}
                />
                <div className="kb-ticket-form__rail">
                  <div
                    className="kb-route kb-route--mini"
                    data-status={draft.src && draft.dst ? (ready ? 'running' : 'success') : 'queued'}
                    aria-hidden="true"
                  >
                    <div className="kb-route__track" />
                  </div>
                  <button
                    type="button"
                    className="kb-icon-btn kb-icon-btn--outline kb-swap-btn"
                    aria-label="출발역과 도착역 바꾸기"
                    disabled={!draft.src && !draft.dst}
                    onClick={() => updateTrip({ src: draft.dst, dst: draft.src })}
                  >
                    <Icon name="swap" size={16} />
                  </button>
                </div>
                <StopButton
                  label="도착"
                  end
                  value={draft.dst}
                  open={sheet === 'dst'}
                  onClick={() => openSheet('dst')}
                />
              </div>

              <div className="kb-rows">
                {rows.map((row) => (
                  <Fragment key={row.field}>
                    <button
                      type="button"
                      className={`kb-rowbtn${row.value ? '' : ' is-empty'}`}
                      onClick={() => openSheet(row.field)}
                    >
                      <span>{row.label}</span>
                      <b>
                        {row.value ??
                          (row.field === 'trains' && beforeTrains.length > 0
                            ? `${beforeTrains[0] === 'date' ? '날짜를' : '역을'} 먼저 골라주세요`
                            : '선택')}
                      </b>
                      <Icon name="chevron" size={16} />
                    </button>
                    {row.field === 'trains' && draft.trains.length > 0 && (
                      <PickedTrains trains={draft.trains} route={draft} />
                    )}
                  </Fragment>
                ))}
              </div>
            </div>

            <div className="kb-ticket__stub">
              <span className="kb-waitlist">
                <small>{waitlistAvailable ? '고른 차편이 모두 매진이면' : '특실만 예약에는 쓸 수 없음'}</small>
                <span>
                  <b>예약대기 신청</b>
                  <button
                    type="button"
                    className="kb-info-btn"
                    aria-label="예약대기 설명"
                    onClick={() => setWaitInfoOpen(true)}
                  >
                    <Icon name="info" size={16} />
                  </button>
                </span>
              </span>
              <Switch
                checked={waitlistAvailable && draft.waitlist}
                disabled={!waitlistAvailable}
                onChange={() => update({ waitlist: !draft.waitlist })}
                label="모두 매진이면 예약대기 신청"
              />
            </div>
          </div>
        </div>

        <div className="kb-progress" aria-label={`${filledCount}/5 입력됨`}>
          {FIELD_ORDER.map((f) => (
            <i key={f} className={filled[f] ? 'is-done' : undefined} />
          ))}
          <span className="kb-caption kb-num">
            {filledCount}/{FIELD_ORDER.length}
          </span>
        </div>
      </div>

      <Sheet
          open={sheet !== null}
          title={sheet ? SHEET_TITLES[sheet] : ''}
          hint={
            towardTrains && sheet !== 'trains'
              ? `${sheet === 'date' ? '날짜를' : '역을'} 고르면 차편 목록으로 이어집니다.`
              : undefined
          }
          onClose={closeSheet}
          fill={sheet === 'trains' || sheet === 'src' || sheet === 'dst'}
          footer={
            sheet === 'trains' ? (
              <TrainPickerFooter
                picked={picked}
                seat={draft.seat}
                notice={notice}
                onRemove={toggleTrain}
                onDone={closeSheet}
              />
            ) : sheet === 'seat' ? (
              <button
                type="button"
                className="kb-btn kb-btn--primary kb-btn--block"
                disabled={seatType === null}
                onClick={() => {
                  update({ seatDone: true })
                  closeSheet()
                }}
              >
                완료
              </button>
            ) : undefined
          }
        >
          {(sheet === 'src' || sheet === 'dst') && (
            <StationPicker
              key={sheet}
              value={sheet === 'src' ? draft.src : draft.dst}
              exclude={sheet === 'src' ? draft.dst : draft.src}
              onSelect={(name) => {
                pickTrip(sheet, name)
              }}
            />
          )}

          {sheet === 'date' && (
            <CalendarPicker
              value={draft.date}
              min={today}
              max={maxDate}
              onSelect={(date) => {
                pickTrip('date', date)
              }}
            />
          )}

          {sheet === 'trains' && filter && (
            <TrainPicker
              filter={filter}
              list={list}
              picked={picked}
              now={draft.date === today ? now.time.replace(':', '') : null}
              onFilter={changeFilter}
              onToggle={(train: Train) => toggleTrain(train)}
            />
          )}

          {sheet === 'seat' && (
            <div className="kb-sheet-body">
              <SeatPicker value={draft.seat} onChange={(seat) => update({ seat })} />
            </div>
          )}
        </Sheet>

      <Dialog
          open={waitInfoOpen} title="예약대기란?" icon={<Icon name="info" size={18} />} onClose={() => setWaitInfoOpen(false)}>
          <p>
            매진된 열차에 대기를 걸어 두면, 취소표가 생겼을 때 코레일이 신청 순서대로 좌석을 배정해
            주는 코레일의 기능입니다.
          </p>
          <ul>
            <li>고른 차편이 모두 매진이면, 예약대기가 열린 차편 중 번호가 가장 앞선 차편에 일반실 예약대기를 걸고 마칩니다.</li>
            <li>좌석이 배정되면 코레일에서 안내 문자가 오며, 정해진 시간 안에 결제해야 합니다.</li>
            <li>
              신청 내역은 코레일톡 앱 → 승차권 예매 → 예약 승차권 조회/취소에서 확인·취소할 수
              있습니다.
            </li>
          </ul>
          <button className="kb-btn kb-btn--primary kb-btn--block" onClick={() => setWaitInfoOpen(false)}>
            확인
          </button>
        </Dialog>
    </Layout>
  )
}

function StopButton({
  label,
  value,
  open,
  end,
  onClick,
}: {
  label: string
  value: string
  open: boolean
  end?: boolean
  onClick: () => void
}) {
  const cls = ['kb-stop-btn', end && 'kb-stop-btn--end', !value && 'is-empty', open && 'is-open']
    .filter(Boolean)
    .join(' ')
  return (
    <button type="button" className={cls} onClick={onClick}>
      <small>{label}</small>
      <b>{value || '선택'}</b>
    </button>
  )
}

/**
 * 역 검색 + 선택 (봇과 같이 검색 결과에서 골라야 확정 → 오타 방지).
 * 검색 전에는 최근 이용 역과 주요 역을 보여 줌
 */
function StationPicker({
  value,
  exclude,
  onSelect,
}: {
  value: string
  exclude: string
  onSelect: (station: string) => void
}) {
  const [text, setText] = useState('')
  const [query, setQuery] = useState('')
  const [page, setPage] = useState(1)
  const [results, setResults] = useState<Station[]>([])
  const [suggestions] = useState(() => [...new Set([...recentStations(), ...MAJOR_STATIONS])].slice(0, 12))

  // 입력 디바운스
  useEffect(() => {
    const trimmed = text.trim()
    const timer = setTimeout(
      () => {
        setQuery(trimmed)
        setPage(1)
        if (!trimmed) setResults([])
      },
      trimmed ? 300 : 0,
    )
    return () => clearTimeout(timer)
  }, [text])

  const search = useQuery({
    queryKey: ['stations', query, page],
    queryFn: () => Api.stations(query, page),
    enabled: query.length > 0,
    staleTime: 60 * 60 * 1000,
  })

  useEffect(() => {
    if (!search.data) return
    setResults((prev) => (page === 1 ? search.data.stations : [...prev, ...search.data.stations]))
  }, [search.data, page])

  const names = query ? results.map((s) => s.name) : suggestions
  const hasMore = query && search.data ? page * search.data.page_size < search.data.total : false

  return (
    <div className="kb-sheet-body kb-sheet-body--station">
      <div className="kb-input-wrap">
        <Icon name="search" size={18} />
        <input
          className="kb-input"
          value={text}
          autoComplete="off"
          enterKeyHint="search"
          placeholder="역 이름 검색"
          aria-label="역 이름 검색"
          onChange={(e) => setText(e.target.value)}
        />
      </div>

      {/* 다음 검색 중에는 이전 결과를 그대로 둠 (깜빡임 방지) */}
      <div className="kb-station-results">
        {query && search.isError ? (
          <div className="kb-station-empty">{(search.error as Error).message}</div>
        ) : query && search.data?.total === 0 ? (
          <div className="kb-station-empty">'{query}' 검색 결과가 없습니다</div>
        ) : query && results.length === 0 ? (
          <div className="kb-station-empty">검색 중…</div>
        ) : (
          <div className="kb-station-grid">
            {[...new Set(names)].map((name) => (
              <button
                key={name}
                type="button"
                className={`kb-station-btn${name === value ? ' is-selected' : ''}`}
                disabled={name === exclude}
                onClick={() => onSelect(name)}
              >
                {name}
              </button>
            ))}
          </div>
        )}

        {hasMore && (
          <button
            type="button"
            className="kb-btn kb-btn--ghost kb-btn--sm kb-station-more"
            disabled={search.isFetching}
            onClick={() => setPage((p) => p + 1)}
          >
            {search.isFetching ? '불러오는 중…' : '더 보기'}
          </button>
        )}
      </div>
    </div>
  )
}

const WEEKDAYS = ['일', '월', '화', '수', '목', '금', '토']

function shiftMonth(month: string, delta: number): string {
  const [y, m] = month.split('-').map(Number)
  const index = y * 12 + (m - 1) + delta
  return `${Math.floor(index / 12)}-${pad2((index % 12) + 1)}`
}

/** 달력 (날짜는 모두 KST 기준 YYYY-MM-DD 문자열로 비교) */
function CalendarPicker({
  value,
  min,
  max,
  onSelect,
}: {
  value: string | null
  min: string
  max: string
  onSelect: (date: string) => void
}) {
  const [month, setMonth] = useState((value ?? min).slice(0, 7))
  const [y, m] = month.split('-').map(Number)
  const firstDow = new Date(Date.UTC(y, m - 1, 1)).getUTCDay()
  const dayCount = new Date(Date.UTC(y, m, 0)).getUTCDate()
  const canPrev = month > min.slice(0, 7)
  const canNext = month < max.slice(0, 7)

  return (
    <div className="kb-sheet-body kb-sheet-body--calendar">
      <div className="kb-calendar__head">
        <div className="kb-calendar__nav">
          <button
            type="button"
            className="kb-icon-btn"
            aria-label="이전 달"
            disabled={!canPrev}
            onClick={() => setMonth(shiftMonth(month, -1))}
          >
            <Icon name="back" size={18} />
          </button>
          <strong aria-live="polite">
            {y}년 {m}월
          </strong>
          <button
            type="button"
            className="kb-icon-btn"
            aria-label="다음 달"
            disabled={!canNext}
            onClick={() => setMonth(shiftMonth(month, 1))}
          >
            <Icon name="chevron" size={18} />
          </button>
        </div>
        <span className="kb-caption">오늘부터 예매 가능한 날짜</span>
      </div>
      <div className="kb-calendar">
        {WEEKDAYS.map((name, i) => (
          <span
            key={name}
            className={`kb-calendar__dow${i === 0 ? ' is-sun' : i === 6 ? ' is-sat' : ''}`}
          >
            {name}
          </span>
        ))}
        {Array.from({ length: firstDow }, (_, i) => (
          <span key={`blank-${i}`} />
        ))}
        {Array.from({ length: dayCount }, (_, i) => {
          const day = i + 1
          const iso = `${month}-${pad2(day)}`
          const dow = (firstDow + i) % 7
          const cls = [
            'kb-calendar__day',
            dow === 0 && 'is-sun',
            dow === 6 && 'is-sat',
            iso === min && 'is-today',
            iso === value && 'is-selected',
          ]
            .filter(Boolean)
            .join(' ')
          return (
            <button
              key={iso}
              type="button"
              className={cls}
              disabled={iso < min || iso > max}
              aria-label={formatDate(iso.replaceAll('-', ''))}
              aria-pressed={iso === value}
              onClick={() => onSelect(iso)}
            >
              {day}
            </button>
          )
        })}
      </div>
    </div>
  )
}
