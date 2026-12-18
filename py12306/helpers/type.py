from py12306.helpers.func import *


@singleton
class UserType:
    ADULT = 1
    CHILD = 2
    STUDENT = 3
    SOLDIER = 4

    dicts = {
        '成人': ADULT,
        '儿童': CHILD,
        '学生': STUDENT,
        '残疾军人、伤残人民警察': SOLDIER,
    }


@singleton
class OrderSeatType:
    dicts = {
        '特等座': 'P',
        '商务座': 9,
        '优选一等座': 'D',
        '一等座': 'M',
        '二等座': 'O',
        '高级软卧': 6,
        '软卧': 4,
        '一等卧': 'I',
        '动卧': 'F',
        '硬卧': 3,
        '二等卧': 'J',
        '软座': 2,
        '硬座': 1,
        '无座': 1,
    }


@singleton
class SeatType:
    NO_SEAT = 26
    dicts = {
        '高级软卧': 21,
        '软卧': 23,
        '一等卧': 23,
        '软座': 24,
        '特等座': 25,
        '无座': NO_SEAT,
        '硬卧': 28,
        '二等卧': 28,
        '硬座': 29,
        '二等座': 30,
        '一等座': 31,
        '商务座': 32,
        '动卧': 33,
    }
