from flask import Blueprint, render_template, redirect, url_for, request, flash
from flask_login import login_user, logout_user, login_required, current_user
from models import db, User, Room

auth = Blueprint('auth', __name__)

@auth.route('/register', methods=['POST'])
def register():
    email = request.form.get('email')
    username = request.form.get('username')
    password = request.form.get('password')

    # 2.1.2 Registration Rules
    user_exists = User.query.filter((User.email == email) | (User.username == username)).first()
    if user_exists:
        flash('Email or Username already exists.')
        return redirect(url_for('auth.register_page'))

    new_user = User(email=email, username=username)
    new_user.set_password(password)
    
    db.session.add(new_user)
    db.session.commit()
    return redirect(url_for('auth.login'))

@auth.route('/login', methods=['POST'])
def login_post():
    email = request.form.get('email')
    password = request.form.get('password')
    remember = True if request.form.get('remember') else False # 2.1.3 Persistent login

    user = User.query.filter_by(email=email).first()

    if not user or not user.check_password(password):
        flash('Please check your login details and try again.')
        return redirect(url_for('auth.login'))

    login_user(user, remember=remember)
    return redirect(url_for('main.chat'))

@auth.route('/logout')
@login_required
def logout():
    logout_user() # 2.1.3 Logs out current session only
    return redirect(url_for('main.index'))

@auth.route('/delete_account', methods=['POST'])
@login_required
def delete_account():
    # 2.1.5 Account Removal Logic
    # SQLAlchemy 'cascade="all, delete-orphan"' on owned_rooms 
    # handles the deletion of rooms, messages, and files automatically.
    user = User.query.get(current_user.id)
    db.session.delete(user)
    db.session.commit()
    logout_user()
    flash('Account and owned data have been permanently deleted.')
    return redirect(url_for('main.index'))

@auth.route('/change_password', methods=['POST'])
@login_required
def change_password():
    new_password = request.form.get('password')
    current_user.set_password(new_password)
    db.session.commit()
    flash('Password updated successfully.')
    return redirect(url_for('main.profile'))