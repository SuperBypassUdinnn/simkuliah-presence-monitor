// client/test/weekly_timetable_test.dart
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:simkuliah_client/core/course_name_case.dart';
import 'package:simkuliah_client/models/meeting_model.dart';
import 'package:simkuliah_client/models/schedule_customization_model.dart';
import 'package:simkuliah_client/models/schedule_model.dart';
import 'package:simkuliah_client/services/presence_service.dart';
import 'package:simkuliah_client/views/widgets/weekly_timetable.dart';

String _isoDate(DateTime date) =>
    '${date.year.toString().padLeft(4, '0')}-'
    '${date.month.toString().padLeft(2, '0')}-'
    '${date.day.toString().padLeft(2, '0')}';

/// ISO date of the next occurrence of [weekday] (1 = Monday), at least
/// tomorrow so the course never counts as finished.
String _nextWeekdayIso(int weekday) {
  final now = DateTime.now();
  var date = DateTime(
    now.year,
    now.month,
    now.day,
  ).add(const Duration(days: 1));
  while (date.weekday != weekday) {
    date = date.add(const Duration(days: 1));
  }
  return _isoDate(date);
}

/// ISO date [days] days before today (always in the past).
String _pastIsoDate(int days) =>
    _isoDate(DateTime.now().subtract(Duration(days: days)));

MeetingModel _meeting(int id, int number, String date) {
  return MeetingModel(
    id: id,
    courseName: 'Kursus',
    meetingNumber: number,
    meetingDate: date,
    simkuliahStatus: 'pending',
    isPresenceOpen: false,
  );
}

ScheduleModel _course({
  required int id,
  required String name,
  required String portalDayIso,
  String secondMeetingIso = '',
  List<MeetingModel> meetings = const [],
}) {
  return ScheduleModel(
    id: id,
    courseCode: 'KODE$id',
    courseName: name,
    classGroup: 'A',
    room: 'R.$id',
    startTime: '08:00:00',
    endTime: '09:40:00',
    lecturerName: 'Dosen $id',
    meetings: meetings.isNotEmpty
        ? meetings
        : [
            _meeting(id * 100 + 1, 1, portalDayIso),
            if (secondMeetingIso.isNotEmpty)
              _meeting(id * 100 + 2, 2, secondMeetingIso),
          ],
  );
}

class _FakeTimetableService extends PresenceService {
  _FakeTimetableService(this.courses, {this.customizations = const []});

  final List<ScheduleModel> courses;
  final List<ScheduleCustomizationModel> customizations;

  @override
  Future<List<ScheduleModel>> fetchSemesterMatrix() async => courses;

  @override
  Future<List<ScheduleCustomizationModel>> fetchCustomizations(
    List<int> scheduleIds,
  ) async => customizations;
}

void _useTallViewport(WidgetTester tester) {
  tester.view.physicalSize = const Size(1080, 2400);
  tester.view.devicePixelRatio = 1.0;
  addTearDown(tester.view.reset);
}

Future<void> _pump(WidgetTester tester, PresenceService service) async {
  _useTallViewport(tester);
  await tester.pumpWidget(
    MaterialApp(
      home: Scaffold(body: WeeklyTimetable(presenceService: service)),
    ),
  );
  await tester.pumpAndSettle();
}

void main() {
  testWidgets('course-level day move re-anchors the section and portal line', (
    tester,
  ) async {
    // Portal (presence) day: Rabu; user moved the course to Kamis 16:35.
    final wednesday = _nextWeekdayIso(3);
    final course = _course(
      id: 1,
      name: 'PRAKTIKUM PENELUSURAN INFORMASI',
      portalDayIso: wednesday,
      secondMeetingIso: _nextWeekdayIso(3) == wednesday
          ? _isoDate(DateTime.parse(wednesday).add(const Duration(days: 7)))
          : wednesday,
    );
    await _pump(
      tester,
      _FakeTimetableService(
        [course],
        customizations: const [
          ScheduleCustomizationModel(
            scheduleId: 1,
            customDayOfWeek: 4,
            customStartTime: '16:35',
            customEndTime: '18:10',
          ),
        ],
      ),
    );

    // Entry section follows the moved day, not the portal weekday.
    expect(find.text('Kamis'), findsOneWidget);
    expect(find.text('Rabu'), findsNothing);
    expect(find.text('Praktikum Penelusuran Informasi'), findsOneWidget);
    expect(find.text('16:35 - 18:10 WIB'), findsOneWidget);
    // Portal reference carries the presence day because it differs.
    expect(find.text('Portal: Rabu 08:00 - 09:40'), findsOneWidget);
  });

  testWidgets('per-meeting timing customization never moves the course', (
    tester,
  ) async {
    // The Big Data case: one meeting carries a one-off timing row while the
    // course itself keeps the original schedule ("Asli" in settings). The
    // weekly timetable must not promote that row to the whole course.
    final portalDay = _nextWeekdayIso(2); // Selasa
    final course = _course(
      id: 2,
      name: 'PRAKTIKUM BIG DATA',
      portalDayIso: portalDay,
      secondMeetingIso: _isoDate(
        DateTime.parse(portalDay).add(const Duration(days: 7)),
      ),
    );
    final movedMeeting = course.meetings.first;
    await _pump(
      tester,
      _FakeTimetableService(
        [course],
        customizations: [
          ScheduleCustomizationModel(
            scheduleId: 2,
            meetingId: movedMeeting.id,
            customStartTime: '08:00',
            customEndTime: '09:40',
          ),
        ],
      ),
    );

    // Section stays on the portal day with the portal window and a short
    // portal reference; no phantom "moved" times.
    expect(find.text('Selasa'), findsOneWidget);
    expect(find.text('08:00 - 09:40 WIB'), findsOneWidget);
    expect(find.text('Portal: Sama'), findsOneWidget);
  });

  testWidgets('courses with no meetings left disappear from the view', (
    tester,
  ) async {
    final finished = _course(
      id: 3,
      name: 'PRAKTIKUM SELESAI',
      portalDayIso: _pastIsoDate(14),
      secondMeetingIso: _pastIsoDate(7),
    );
    final upcoming = _course(
      id: 4,
      name: 'PRAKTIKUM BERJALAN',
      portalDayIso: _nextWeekdayIso(5), // Jumat
    );
    await _pump(tester, _FakeTimetableService([finished, upcoming]));

    expect(find.text('Praktikum Berjalan'), findsOneWidget);
    expect(find.text('Praktikum Selesai'), findsNothing);
    expect(find.textContaining('Portal: Sama'), findsOneWidget);
  });

  testWidgets('all-finished semester shows the empty state', (tester) async {
    final finished = _course(
      id: 5,
      name: 'PRAKTIKUM HABIS',
      portalDayIso: _pastIsoDate(21),
      secondMeetingIso: _pastIsoDate(14),
    );
    await _pump(tester, _FakeTimetableService([finished]));

    expect(
      find.text('Tidak ada jadwal kuliah mendatang semester ini.'),
      findsOneWidget,
    );
  });

  test('courseTitleCase keeps codes and acronyms intact', () {
    expect(courseTitleCase('PRAKTIKUM BIG DATA'), 'Praktikum Big Data');
    expect(courseTitleCase('KECERDASAN ARTIFISIAL'), 'Kecerdasan Artifisial');
    expect(courseTitleCase('SINF6087'), 'SINF6087');
    expect(courseTitleCase('DASAR-DASAR IoT'), 'Dasar-Dasar IoT');
    expect(courseTitleCase(''), '');
  });
}
