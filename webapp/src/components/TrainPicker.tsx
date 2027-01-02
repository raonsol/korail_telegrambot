import { useInfiniteQuery } from '@tanstack/react-query'
import { Api, type Train, type TrainChoice, type TrainType } from '../api'
import { formatTime, trainNumber, type SeatSelection } from '../format'
import { ErrorBox } from './Feedback'
import { Icon } from './Icon'

/** 한 작업에 고를 수 있는 차편 수 (서버 core/schemas.py MAX_TRAINS 와 같은 값) */
export const MAX_TRAINS = 3

/** 고른 차편. 좌석 현황은 고른 시점 기준 (이전 예약에서 가져온 차편은 없음) */
export type PickedTrain = TrainChoice & Partial<Train>

export interface TrainFilter {
  date: string // YYYY-MM-DD
  src: string
  dst: string
  train: TrainType
  nearby: boolean
  /** 이 시각부터 보기 (HHMM). 오늘의 지난 시각이면 서버가 지금부터 조회 */
  from: string
}

export function trainKey(t: TrainChoice): string {
  return [t.train_no, t.dep_time, t.dep_station, t.arr_station].join('|')
}

/** 지금 좌석이 있어 시작하자마자 예약될 차편인지 */
export function seatOpen(t: PickedTrain, seat: SeatSelection): boolean {
  return Boolean((seat.general && t.general_seat) || (seat.special && t.special_seat))
}

/** 차편 목록. 한 번에 한 쪽(코레일 조회 1회)만 받고 "더 보기"로 이어 받음 */
export function useTrainList(filter: TrainFilter | null) {
  const query = useInfiniteQuery({
    queryKey: ['trains', filter],
    queryFn: ({ pageParam }) =>
      Api.trains({
        date: filter!.date,
        src: filter!.src,
        dst: filter!.dst,
        start: pageParam,
        train_type: filter!.train,
        nearby: filter!.nearby ? 'true' : 'false',
      }),
    initialPageParam: filter?.from ?? '0000',
    getNextPageParam: (last) => last.next_start,
    enabled: filter !== null,
    // 좌석 현황은 계속 바뀌지만 서버도 30초 캐시하므로 그 안에는 다시 묻지 않음
    staleTime: 30_000,
    refetchOnWindowFocus: false,
    retry: false,
  })
  // 다음 쪽은 앞 쪽의 마지막 열차 시각부터라 경계의 열차가 다시 나옴
  const trains = new Map<string, Train>()
  for (const page of query.data?.pages ?? []) {
    for (const t of page.trains) trains.set(trainKey(t), t)
  }
  return { query, trains: [...trains.values()] }
}

const JUMPS = [
  { from: '0900', label: '9시' },
  { from: '1200', label: '12시' },
  { from: '1500', label: '15시' },
  { from: '1800', label: '18시' },
  { from: '2100', label: '21시' },
]

/** 차편 시트 내용: 목록 조건, 시각 이동, 여러 편 고르기 (고른 순서 = 우선순위) */
export function TrainPicker({
  filter,
  list,
  picked,
  now,
  onFilter,
  onToggle,
}: {
  filter: TrainFilter
  list: ReturnType<typeof useTrainList>
  picked: PickedTrain[]
  /** 오늘 출발이면 현재 시각 (HHMM), 아니면 null */
  now: string | null
  onFilter: (patch: Partial<Pick<TrainFilter, 'train' | 'nearby' | 'from'>>) => void
  onToggle: (train: Train) => void
}) {
  const { query, trains } = list
  const ranks = new Map(picked.map((t, i) => [trainKey(t), i + 1]))
  const jumps = [
    { from: '0000', label: now ? '지금' : '새벽' },
    ...JUMPS.filter((j) => !now || j.from > now),
  ]
  // 목록은 고른 시각부터라 그 위로는 스크롤할 것이 없음 - 맨 위에서 앞 시각으로 가는 버튼을 둠
  const earlier = jumps.filter((j) => j.from < filter.from).pop()
  const hours = new Map<string, Train[]>()
  for (const t of trains) {
    const hour = t.dep_time.slice(0, 2)
    hours.set(hour, [...(hours.get(hour) ?? []), t])
  }

  return (
    <div className="kb-sheet-body kb-sheet-body--trains">
      <div className="kb-trainbar">
        <div className="kb-filter">
          {(['KTX', 'ALL'] as const).map((type) => (
            <button
              key={type}
              type="button"
              className={filter.train === type ? 'is-selected' : undefined}
              aria-pressed={filter.train === type}
              onClick={() => onFilter({ train: type })}
            >
              {type === 'KTX' ? 'KTX만' : '모든 열차'}
            </button>
          ))}
          <button
            type="button"
            className={filter.nearby ? 'is-selected' : undefined}
            aria-pressed={filter.nearby}
            onClick={() => onFilter({ nearby: !filter.nearby })}
          >
            인근역 포함
          </button>
        </div>
        <button
          type="button"
          className="kb-icon-btn"
          aria-label="좌석 현황 새로고침"
          disabled={query.isFetching}
          onClick={() => query.refetch()}
        >
          <Icon name="refresh" size={18} />
        </button>
      </div>

      <div className="kb-jump" role="group" aria-label="이 시각부터 보기">
        {jumps.map((j) => (
          <button
            key={j.from}
            type="button"
            className={filter.from === j.from ? 'is-selected' : undefined}
            aria-pressed={filter.from === j.from}
            onClick={() => onFilter({ from: j.from })}
          >
            {j.label}
          </button>
        ))}
      </div>

      {/* key: 조건이 바뀌면 목록을 맨 위부터.
          data-no-sheet-drag: 맨 위에서 더 이른 열차를 보려고 끌어내릴 때 시트가 닫히지 않게 (시트는 제목 쪽을 끌어 닫음) */}
      <div
        key={JSON.stringify(filter)}
        className="kb-picklist"
        data-no-sheet-drag
        role="group"
        aria-label="차편 목록"
        aria-busy={query.isFetching}
      >
        {query.isPending ? (
          <div className="kb-picklist__state">
            <span className="kb-spinner" />
            열차를 불러오는 중…
          </div>
        ) : trains.length === 0 && !query.isError ? (
          <p className="kb-picklist__state">
            이 시각 이후에 출발하는 열차가 없습니다. 더 이른 시각이나 모든 열차를 눌러 보세요.
          </p>
        ) : (
          <>
            {earlier && trains.length > 0 && (
              <button
                type="button"
                className="kb-btn kb-btn--ghost kb-picklist__more"
                onClick={() => onFilter({ from: earlier.from })}
              >
                이전 열차 보기
              </button>
            )}
            {[...hours].map(([hour, items]) => (
              <section key={hour} aria-label={`${Number(hour)}시대`}>
                <div className="kb-hour">{Number(hour)}시대</div>
                {items.map((t) => (
                  <TrainRow
                    key={trainKey(t)}
                    train={t}
                    rank={ranks.get(trainKey(t))}
                    showStations={t.dep_station !== filter.src || t.arr_station !== filter.dst}
                    onToggle={() => onToggle(t)}
                  />
                ))}
              </section>
            ))}
          </>
        )}

        {query.isError ? (
          <div className="kb-picklist__state">
            <ErrorBox error={query.error} />
            <button
              type="button"
              className="kb-btn kb-btn--sm"
              disabled={query.isFetching}
              onClick={() => (query.isFetchNextPageError ? query.fetchNextPage() : query.refetch())}
            >
              {query.isFetching ? '불러오는 중…' : '다시 조회'}
            </button>
          </div>
        ) : query.hasNextPage ? (
          <button
            type="button"
            className="kb-btn kb-btn--ghost kb-picklist__more"
            disabled={query.isFetching}
            onClick={() => query.fetchNextPage()}
          >
            {query.isFetchingNextPage ? '불러오는 중…' : '이후 열차 더 보기'}
          </button>
        ) : (
          trains.length > 0 && <p className="kb-picklist__end">막차까지 모두 보았습니다.</p>
        )}
      </div>
    </div>
  )
}

function TrainRow({
  train: t,
  rank,
  showStations,
  onToggle,
}: {
  train: Train
  rank?: number
  showStations: boolean
  onToggle: () => void
}) {
  return (
    <button
      type="button"
      className="kb-pick"
      role="checkbox"
      aria-checked={rank !== undefined}
      onClick={onToggle}
    >
      <Rank value={rank} />
      <span>
        <b className="kb-num">
          {formatTime(t.dep_time)}
          <i aria-hidden="true">→</i>
          {formatTime(t.arr_time)}
        </b>
        <small>
          {t.train_type} {trainNumber(t.train_no)}
          {t.duration_minutes !== null && ` · ${durationLabel(t.duration_minutes)}`}
          {showStations && t.dep_station && t.arr_station && (
            <em>
              {' '}
              {t.dep_station}→{t.arr_station}
            </em>
          )}
        </small>
      </span>
      <span className="kb-pick__seats">
        {t.general_seat || t.special_seat ? (
          <>
            {t.general_seat && <span className="kb-seatchip is-on">일반 가능</span>}
            {t.special_seat && <span className="kb-seatchip is-on">특실 가능</span>}
          </>
        ) : (
          <>
            {t.waitlist && <span className="kb-seatchip is-wait">대기 가능</span>}
            <span className="kb-seatchip">매진</span>
          </>
        )}
      </span>
    </button>
  )
}

/** 우선순위 번호 (고르지 않았으면 빈 동그라미) */
function Rank({ value }: { value?: number }) {
  return (
    <span className={`kb-rank${value ? ' is-on' : ''}`} aria-label={value ? `${value}순위` : undefined}>
      {value}
    </span>
  )
}

/** 시트 아래: 고른 차편(누르면 빠짐), 안내, 완료 */
export function TrainPickerFooter({
  picked,
  seat,
  notice,
  onRemove,
  onDone,
}: {
  picked: PickedTrain[]
  seat: SeatSelection
  /** 한도 초과, 조건이 바뀌어 빠진 차편 등 */
  notice: string | null
  onRemove: (train: PickedTrain) => void
  onDone: () => void
}) {
  const open = picked.find((t) => seatOpen(t, seat))
  return (
    <div className="kb-trainfoot">
      {picked.length > 0 && (
        <div className="kb-tray" role="group" aria-label="고른 차편 (우선순위 순)">
          {picked.map((t, i) => (
            <button
              key={trainKey(t)}
              type="button"
              aria-label={`${i + 1}순위 ${formatTime(t.dep_time)} ${t.train_type} ${trainNumber(t.train_no)} 선택 해제`}
              onClick={() => onRemove(t)}
            >
              <Rank value={i + 1} />
              <span className="kb-num">{formatTime(t.dep_time)}</span>
              <Icon name="x" size={14} />
            </button>
          ))}
        </div>
      )}
      <p className={`kb-footnote${notice ? ' is-notice' : open ? ' is-now' : ''}`} role="status">
        {notice ??
          (open
            ? `${formatTime(open.dep_time)} 열차는 지금 자리가 있어 바로 예약될 수 있습니다.`
            : picked.length > 0
              ? '번호가 앞선 차편부터 확인해 1편만 예약합니다.'
              : `매진된 차편도 ${MAX_TRAINS}편까지 고를 수 있습니다. 고른 순서가 우선순위입니다.`)}
      </p>
      <button
        type="button"
        className="kb-btn kb-btn--primary kb-btn--block"
        disabled={picked.length === 0}
        onClick={onDone}
      >
        {picked.length > 0 ? `${picked.length}편 선택 완료` : '차편을 골라주세요'}
      </button>
    </div>
  )
}

/** 고른 차편 목록 (승차권 폼, 예약 상세). hit: 예약된 차편 번호 */
export function PickedTrains({
  trains,
  route,
  hit,
}: {
  trains: TrainChoice[]
  route: { src: string; dst: string }
  hit?: string
}) {
  return (
    <ol className="kb-picked">
      {trains.map((t, i) => {
        const isHit = hit !== undefined && trainNumber(t.train_no) === hit
        const nearby =
          t.dep_station && t.arr_station && (t.dep_station !== route.src || t.arr_station !== route.dst)
        return (
          <li key={trainKey(t)} className={hit !== undefined && !isHit ? 'is-off' : undefined}>
            <Rank value={i + 1} />
            <span className="kb-num">{formatTime(t.dep_time)}</span>
            <span>
              {t.train_type} {trainNumber(t.train_no)}
              {nearby && ` · ${t.dep_station}→${t.arr_station}`}
            </span>
            {isHit && <span className="kb-badge kb-badge--success">예약됨</span>}
          </li>
        )
      })}
    </ol>
  )
}

/** 135 → 2시간 15분 */
function durationLabel(minutes: number): string {
  const h = Math.floor(minutes / 60)
  const m = minutes % 60
  return [h ? `${h}시간` : '', m ? `${m}분` : ''].filter(Boolean).join(' ') || '0분'
}
