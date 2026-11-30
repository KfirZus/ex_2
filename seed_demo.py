"""Creates demo users and a demo course so the class demo works immediately.
Run once:  python seed_demo.py
Teacher: teacher / 1234      Students: student1..student5 / 1234     Course join code: DEMO01
"""
from werkzeug.security import generate_password_hash

from app import app, db, execute, init_db, query

init_db()
with app.app_context():
    if not query("SELECT 1 FROM users WHERE username='teacher'", one=True):
        teacher_id = execute("INSERT INTO users(username,pw,role,name) VALUES(?,?,?,?)",
                  "teacher", generate_password_hash("1234"), "teacher", "המרצה")
        course_id = execute("INSERT INTO courses(name,day,time,end_time,code,teacher_id) VALUES(?,?,?,?,?,?)",
                  "מבוא להנדסת תוכנה", "ראשון", "10:00", "12:00", "DEMO01", teacher_id)
        for number in range(1, 6):
            student_id = execute("INSERT INTO users(username,pw,role,name) VALUES(?,?,?,?)",
                      "student%d" % number, generate_password_hash("1234"), "student", "תלמיד %d" % number)
            db().execute("INSERT OR IGNORE INTO enroll VALUES(?,?)", (course_id, student_id))
        db().commit()
        print("Demo data created.")
    else:
        print("Demo data already exists.")
