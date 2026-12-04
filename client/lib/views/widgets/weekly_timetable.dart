/// Purpose: Weekly class-entry timetable ("Jadwal Masuk") grouped by weekday.
/// Data & Logic Flow: Fetches the semester schedules plus the course-level schedule customizations, derives each course's class-entry day (custom_day_of_week when the course was moved, otherwise the majority weekday of its meeting dates) and effective lecture window, hides courses whose meetings have all finished, and silently refetches on refresh-bus events.
/// Key Components: WeeklyTimetable
import 'dart:async';

import 'package:flutter/material.dart';

import '../../core/course_name_case.dart';
import '../../core/load_epoch_guard.dart';
import '../../core/refresh_bus.dart';
import '../../models/schedule_customization_model.dart';
import '../../models/schedule_model.dart';
import '../../services/presence_service.dart';
import 'error_state_view.dart';

/// Indonesian day names indexed by `DateTime.weekday` (1 = Monday).
const List<String> _dayNames = [
  'Senin',
  'Selasa',
  'Rabu',
  'Kamis',
  'Jumat',
  'Sabtu',
  'Minggu',
];

/// Weekly class-entry timetable: one section per weekday listing the courses
/// scheduled that day with their effective lecture window. Distinct from the
/// presence feed ("Jadwal Absen"), which is about today's attendance windows.
class WeeklyTimetable extends StatefulWidget {
  final PresenceService? presenceService;

  const WeeklyTimetable({super.key, this.presenceService});

  @override
  State<WeeklyTimetable> createState() => _WeeklyTimetableState();
}

class _WeeklyTimetableState extends State<WeeklyTimetable> {
  late final PresenceService _service;
  final LoadEpochGuard _loadGuard = LoadEpochGuard();
  StreamSubscription<void>? _refreshSub;
  List<ScheduleModel>? _courses;
  List<ScheduleCustomizationModel> _customizations = const [];
  bool _loading = true;
  Object? _error;

  @override
  void initState() {
    super.initState();
    _service = widget.presenceService ?? PresenceService();
    unawaited(_load(silent: false));
    _refreshSub = RefreshBus.instance.stream.listen(
      (_) => unawaited(_load(silent: _courses != null, force: true)),
    );
  }

  @override
  void dispose() {
    unawaited(_refreshSub?.cancel());
    super.dispose();
  }

  /// Fetch the semester schedules and the raw course-level customizations.
  /// [silent] keeps cached data on screen and swaps it in place when the
  /// fetch completes. The raw rows (not the per-meeting resolved ones) are
  /// what the timetable needs: only a course-level row (`meeting_id` null)
  /// may move the whole course to another day or window — a one-off moved
  /// meeting must not re-anchor every week.
  Future<void> _load({required bool silent, bool force = false}) async {
    final epoch = _loadGuard.tryBegin(
      timeout: _service.requestTimeout,
      force: force,
    );
    if (epoch == null) return;
    if (!silent || _courses == null) {
      setState(() {
        _loading = true;
        _error = null;
      });
    }
    try {
      final courses = await _service.fetchSemesterMatrix();
      var customizations = const <ScheduleCustomizationModel>[];
      final scheduleIds = courses.map((c) => c.id).toList();
      if (scheduleIds.isNotEmpty) {
        try {
          customizations = await _service.fetchCustomizations(scheduleIds);
        } catch (_) {
          // Non-fatal: the timetable falls back to portal day and times.
        }
      }
      if (!mounted || !_loadGuard.isCurrent(epoch)) return;
      setState(() {
        _courses = courses;
        _customizations = customizations;
        _loading = false;
        _error = null;
      });
    } catch (error) {
      if (!mounted || !_loadGuard.isCurrent(epoch)) return;
      if (_courses == null) {
        setState(() {
          _loading = false;
          _error = error;
        });
      }
    } finally {
      _loadGuard.complete(epoch);
    }
  }

  /// The course-level customization row (`meeting_id` null) for a schedule,
  /// or null when the course keeps the original portal schedule.
  ScheduleCustomizationModel? _courseCustomizationOf(int scheduleId) {
    for (final c in _customizations) {
      if (c.scheduleId == scheduleId && c.meetingId == null) return c;
    }
    return null;
  }

  /// The course's portal day: the most common weekday across its meetings'
  /// dates. Returns null when no meeting date is parseable.
  int? _majorityWeekdayOf(ScheduleModel schedule) {
    final counts = <int, int>{};
    for (final meeting in schedule.meetings) {
      final date = DateTime.tryParse(meeting.meetingDate);
      if (date == null) continue;
      counts.update(date.weekday, (n) => n + 1, ifAbsent: () => 1);
    }
    if (counts.isEmpty) return null;
    final sorted = counts.entries.toList()
      ..sort((a, b) => b.value.compareTo(a.value));
    return sorted.first.key;
  }

  /// False only when every dated meeting lies strictly before today: the
  /// course has no meetings left, so it no longer belongs in the weekly
  /// timetable. Courses without any parsable date stay visible.
  bool _hasUpcomingMeeting(ScheduleModel schedule) {
    final now = DateTime.now();
    final today = DateTime(now.year, now.month, now.day);
    var sawDate = false;
    for (final meeting in schedule.meetings) {
      final date = DateTime.tryParse(meeting.meetingDate);
      if (date == null) continue;
      sawDate = true;
      if (!date.isBefore(today)) return true;
    }
    return !sawDate;
  }

  /// Trim a database time string to `HH:mm`.
  String _shortTime(String raw) {
    final match = RegExp(r'(\d{2})[:.](\d{2})').firstMatch(raw);
    if (match == null) return raw;
    return '${match.group(1)}:${match.group(2)}';
  }

  /// Shift an `HH:mm` string by a signed minute count.
  String? _shiftTime(String hhmm, int minutes) {
    final match = RegExp(r'(\d{2}):(\d{2})').firstMatch(hhmm);
    if (match == null) return null;
    final base = DateTime(
      2000,
      1,
      1,
      int.parse(match.group(1)!),
      int.parse(match.group(2)!),
    );
    final shifted = base.add(Duration(minutes: minutes));
    final hour = shifted.hour.toString().padLeft(2, '0');
    final minute = shifted.minute.toString().padLeft(2, '0');
    return '$hour:$minute';
  }

  /// The class-entry window (start, end) as `HH:mm` pair: a course-level
  /// absolute override wins, then a relative offset, then the portal window.
  (String, String) _entryWindow(
    ScheduleModel schedule,
    ScheduleCustomizationModel? cust,
  ) {
    final portalStart = _shortTime(schedule.startTime);
    final portalEnd = _shortTime(schedule.endTime);
    if (cust == null) return (portalStart, portalEnd);

    final customStart = cust.customStartTime;
    final customEnd = cust.customEndTime;
    if (customStart != null && customEnd != null) {
      return (_shortTime(customStart), _shortTime(customEnd));
    }
    if (cust.timeOffsetMinutes != 0) {
      final start = _shiftTime(portalStart, cust.timeOffsetMinutes);
      final end = _shiftTime(portalEnd, cust.timeOffsetMinutes);
      if (start != null && end != null) return (start, end);
    }
    return (portalStart, portalEnd);
  }

  /// Secondary portal-reference line shown under the entry window on every
  /// card: "Portal: Sama" when the presence window matches the entry window,
  /// otherwise the portal window prefixed with the portal (presence) day
  /// whenever it differs from the entry day.
  String _portalLabel(
    ScheduleModel schedule,
    ScheduleCustomizationModel? cust,
    int? entryDay,
  ) {
    final portalDay = _majorityWeekdayOf(schedule);
    final (entryStart, entryEnd) = _entryWindow(schedule, cust);
    final portalStart = _shortTime(schedule.startTime);
    final portalEnd = _shortTime(schedule.endTime);
    final sameDay = entryDay == portalDay;
    if (entryStart == portalStart && entryEnd == portalEnd && sameDay) {
      return 'Portal: Sama';
    }
    final dayPrefix = (portalDay != null && !sameDay)
        ? '${_dayNames[portalDay - 1]} '
        : '';
    return 'Portal: $dayPrefix$portalStart - $portalEnd';
  }

  /// Entry start as minutes since midnight, for within-day sorting.
  int _sortKeyOf(ScheduleModel schedule, ScheduleCustomizationModel? cust) {
    final (start, _) = _entryWindow(schedule, cust);
    final match = RegExp(r'(\d{1,2})[:.](\d{2})').firstMatch(start);
    if (match == null) return 24 * 60;
    return (int.tryParse(match.group(1)!) ?? 0) * 60 +
        (int.tryParse(match.group(2)!) ?? 0);
  }

  @override
  Widget build(BuildContext context) {
    if (_loading && _courses == null) {
      return const Center(child: CircularProgressIndicator());
    }
    if (_error != null && _courses == null) {
      return ErrorStateView(
        title: 'Gagal memuat jadwal mingguan',
        error: _error,
        onRetry: () => unawaited(_load(silent: false, force: true)),
      );
    }

    final courses = _courses ?? const <ScheduleModel>[];
    if (courses.isEmpty) {
      return const Center(
        child: Text(
          'Belum ada jadwal semester.',
          style: TextStyle(color: Colors.grey),
        ),
      );
    }

    // Courses with no meetings left disappear from the weekly view.
    final upcoming = courses.where(_hasUpcomingMeeting).toList();
    if (upcoming.isEmpty) {
      return const Center(
        child: Text(
          'Tidak ada jadwal kuliah mendatang semester ini.',
          style: TextStyle(color: Colors.grey),
        ),
      );
    }

    // Group courses by class-entry day; courses without a resolvable day
    // fall into an "unknown" bucket rendered last under a neutral header.
    final byDay = <int, List<ScheduleModel>>{};
    final unknown = <ScheduleModel>[];
    for (final course in upcoming) {
      final cust = _courseCustomizationOf(course.id);
      final day = cust?.customDayOfWeek ?? _majorityWeekdayOf(course);
      if (day == null) {
        unknown.add(course);
      } else {
        byDay.putIfAbsent(day, () => []).add(course);
      }
    }
    for (final list in byDay.values) {
      list.sort(
        (a, b) => _sortKeyOf(
          a,
          _courseCustomizationOf(a.id),
        ).compareTo(_sortKeyOf(b, _courseCustomizationOf(b.id))),
      );
    }

    final todayWeekday = DateTime.now().weekday;
    final sections = <Widget>[];
    for (var day = 1; day <= 7; day++) {
      final dayCourses = byDay[day];
      if (dayCourses == null || dayCourses.isEmpty) continue;
      sections.add(
        _buildDaySection(context, day, dayCourses, day == todayWeekday),
      );
    }
    if (unknown.isNotEmpty) {
      sections.add(_buildDaySection(context, null, unknown, false));
    }

    return RefreshIndicator(
      onRefresh: () => _load(silent: true, force: true),
      child: ListView(
        physics: const AlwaysScrollableScrollPhysics(),
        padding: const EdgeInsets.all(16),
        children: [
          for (var i = 0; i < sections.length; i++) ...[
            if (i > 0) const SizedBox(height: 16),
            sections[i],
          ],
        ],
      ),
    );
  }

  Widget _buildDaySection(
    BuildContext context,
    int? day,
    List<ScheduleModel> dayCourses,
    bool isToday,
  ) {
    final theme = Theme.of(context);
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Row(
          children: [
            Text(
              day == null ? 'Hari Tidak Diketahui' : _dayNames[day - 1],
              style: theme.textTheme.titleSmall?.copyWith(
                fontWeight: FontWeight.bold,
                color: isToday ? theme.colorScheme.primary : null,
              ),
            ),
            if (isToday) ...[
              const SizedBox(width: 6),
              Container(
                padding: const EdgeInsets.symmetric(horizontal: 6, vertical: 1),
                decoration: BoxDecoration(
                  color: theme.colorScheme.primaryContainer,
                  borderRadius: BorderRadius.circular(6),
                ),
                child: Text(
                  'Hari ini',
                  style: TextStyle(
                    fontSize: 10,
                    fontWeight: FontWeight.w600,
                    color: theme.colorScheme.onPrimaryContainer,
                  ),
                ),
              ),
            ],
            const SizedBox(width: 8),
            const Expanded(child: Divider()),
          ],
        ),
        const SizedBox(height: 8),
        for (final course in dayCourses)
          Padding(
            padding: const EdgeInsets.only(bottom: 8),
            child: _buildCourseTile(context, course),
          ),
      ],
    );
  }

  Widget _buildCourseTile(BuildContext context, ScheduleModel course) {
    final theme = Theme.of(context);
    final cust = _courseCustomizationOf(course.id);
    final entryDay = cust?.customDayOfWeek ?? _majorityWeekdayOf(course);
    final (entryStart, entryEnd) = _entryWindow(course, cust);
    return Container(
      padding: const EdgeInsets.all(12),
      decoration: BoxDecoration(
        color: theme.cardColor,
        borderRadius: BorderRadius.circular(10),
        border: Border.all(color: Colors.grey.withOpacity(0.15)),
      ),
      child: Row(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Expanded(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Text(
                  courseTitleCase(course.courseName),
                  style: const TextStyle(
                    fontWeight: FontWeight.bold,
                    fontSize: 13,
                  ),
                  maxLines: 2,
                  overflow: TextOverflow.ellipsis,
                ),
                const SizedBox(height: 2),
                Text(
                  '${course.courseCode} · Kelas ${course.classGroup}'
                  '${course.room.isNotEmpty ? ' · ${course.room}' : ''}',
                  style: TextStyle(
                    fontSize: 11,
                    color: theme.colorScheme.onSurfaceVariant,
                  ),
                ),
                if (course.lecturerName.isNotEmpty &&
                    course.lecturerName.toLowerCase() != 'dosen') ...[
                  const SizedBox(height: 2),
                  Text(
                    course.lecturerName,
                    style: TextStyle(
                      fontSize: 10,
                      color: theme.colorScheme.onSurfaceVariant,
                    ),
                    maxLines: 1,
                    overflow: TextOverflow.ellipsis,
                  ),
                ],
              ],
            ),
          ),
          const SizedBox(width: 10),
          Column(
            crossAxisAlignment: CrossAxisAlignment.end,
            children: [
              Text(
                '$entryStart - $entryEnd WIB',
                style: const TextStyle(
                  fontSize: 12,
                  fontWeight: FontWeight.w600,
                ),
              ),
              const SizedBox(height: 2),
              Text(
                _portalLabel(course, cust, entryDay),
                style: TextStyle(
                  fontSize: 10,
                  color: theme.colorScheme.onSurfaceVariant,
                ),
              ),
            ],
          ),
        ],
      ),
    );
  }
}
