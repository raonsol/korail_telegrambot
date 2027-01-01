"""테스트용 차편 (core.schemas.TrainChoice 형식과 pykorail 조회 결과)"""

from unittest.mock import Mock


def choice(dep="0900", no="101", arr="1130", **extra):
    """예약 요청·워커 spec 의 차편"""
    return {
        "train_no": no,
        "train_type": "KTX",
        "dep_time": dep,
        "arr_time": arr,
        "dep_station": "서울",
        "arr_station": "부산",
        **extra,
    }


def found(dep="0900", no="101", seat=False, waitlist=False, src="서울", dst="부산"):
    """조회 결과의 열차"""
    train = Mock(
        train_no=no, dep_time=f"{dep}00", dep_name=src, arr_name=dst, name=f"T{no}"
    )
    train.has_seat.return_value = seat
    train.has_waiting_list.return_value = waitlist
    return train
